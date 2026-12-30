"""
Read-only PostgreSQL access for the web API.

Reuses the INGEST connection env convention (INGEST_DB_*). Only SELECTs are
issued. photo_id is always passed as a query parameter, never interpolated.
"""

from __future__ import annotations

import os
from datetime import datetime

from psycopg.types.json import Json

from app.api import fingerprints
from app.api.config import ORIGINALS_ROOTS, display_source_directory, source_root_label
from app.api.file_access import original_missing_for_grid
from app.api.schemas import (
    DinoBatchSummary,
    DinoRunSummary,
    HybridRunSummary,
    PhotoSummary,
)
from app.hybrid import config as hybrid_config
from app.ingest.database import get_connection


# Значение фильтра «Требуют проверки» в панели адресов. Настоящие адреса — целые id,
# поэтому слово не может столкнуться с ними.
REVIEW_ADDRESS_ID = "review"
REVIEW_ADDRESS_VALUE = f"addr:{REVIEW_ADDRESS_ID}"
REVIEW_NAME = "Требуют проверки"

# «Нераспознанные» (тестовый режим администратора): фото с низкой
# уверенностью, где номер таблички не помог. Причины различаются, чтобы было
# видно, почему номер не сопоставлен.
UNRESOLVED_ADDRESS_ID = "unresolved"
UNRESOLVED_ADDRESS_VALUE = f"addr:{UNRESOLVED_ADDRESS_ID}"
UNRESOLVED_NAME = "Нераспознанные"

# Ниже этого DINO-сходства фото считается «с низкой уверенностью».
UNRESOLVED_LOW_CONFIDENCE = 0.80
# Ниже этого — «очень низкая»: кадр остаётся в корзине без оглядки на серию.
UNRESOLVED_VERY_LOW_CONFIDENCE = 0.70


def _threshold_from_env(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default
    return max(0.0, min(1.0, value))


def unresolved_low_confidence() -> float:
    return _threshold_from_env(
        "SCENE_UNRESOLVED_LOW_CONFIDENCE", UNRESOLVED_LOW_CONFIDENCE
    )


def _unresolved_min_margin() -> float:
    """Минимальный разрыв top-1/top-2 для «Нераспознанных» (0 — выключено)."""

    from app.hybrid import config as hybrid_config

    try:
        return float(hybrid_config.min_margin())
    except Exception:  # noqa: BLE001 - без базы остаётся умолчание
        return 0.015


def unresolved_very_low_confidence() -> float:
    return _threshold_from_env(
        "SCENE_UNRESOLVED_VERY_LOW_CONFIDENCE", UNRESOLVED_VERY_LOW_CONFIDENCE
    )

UNRESOLVED_REASONS = {
    # Номера нет и сопоставить нечего.
    "no_number": "без номера таблички",
    # Номер есть, но такого номера нет в справочнике адресов.
    "number_not_in_pool": "номера нет в пуле",
    # Номер есть в пуле, но вердикт Hybrid указывает на другой адрес.
    "number_mismatch": "номер не сходится с вердиктом",
    # Номер есть в пуле, а адрес фото вообще не назначен.
    "number_unmapped": "номер есть, адрес не назначен",
}


def _latest_hybrid_final_sql(photo_ref: str) -> str:
    """
    `hybrid_final_id` of the LATEST DONE HYBRID verdict (NULL if no match).

    Runs append rows, so an older successful verdict must not outlive a newer
    "no match" verdict. Callers use the same expression for the grid, the
    address panel and statistics.
    """

    return (
        "(SELECT h.hybrid_final_id FROM public.hybrid_results AS h "
        f"WHERE h.photo_id = {photo_ref}.photo_id AND h.status = 'DONE' "
        "ORDER BY h.finished_at DESC NULLS LAST, h.hybrid_run_id DESC "
        "LIMIT 1)"
    )


def _latest_arbitrated_sql(photo_ref: str) -> str:
    """
    Последний DONE-вердикт прошёл арбитраж (``arbitrated_at`` проставлен).

    Такой финал принят без порога уверенности: вердикты по номеру таблички,
    серии и соседям арбитраж подтверждает целиком, и фото не остаётся
    в корзине «Требуют проверки» из-за слабого DINO-сходства.
    """

    return (
        "COALESCE((SELECT h.arbitrated_at IS NOT NULL "
        "FROM public.hybrid_results AS h "
        f"WHERE h.photo_id = {photo_ref}.photo_id AND h.status = 'DONE' "
        "ORDER BY h.finished_at DESC NULLS LAST, h.hybrid_run_id DESC "
        "LIMIT 1), FALSE)"
    )


def _latest_confidence_sql(photo_ref: str) -> str:
    """
    DINO-сходство выбранного кандидата (0…1) последнего вердикта HYBRID.

    Это `dino_candidates.score` первого ранга для того же DINO-прогона, что
    породил вердикт. Взвешенная сумма гибрида (`hybrid_score`, ~12) зависит от
    числа кандидатов и бонуса за согласие соседей, поэтому для порога не
    годится. NULL — вердикта нет либо у прогона нет кандидатов.
    """

    return (
        "(SELECT c.score FROM public.hybrid_results AS h "
        "JOIN public.dino_candidates AS c "
        "  ON c.run_id = h.dino_run_id AND c.rank = 1 "
        f"WHERE h.photo_id = {photo_ref}.photo_id AND h.status = 'DONE' "
        "ORDER BY h.finished_at DESC NULLS LAST, h.hybrid_run_id DESC "
        "LIMIT 1)"
    )


def _selected_similarity_scope(
    addresses: list[str] | None,
) -> tuple[list[int], list[str]]:
    """
    Разобрать выбранные адреса для сортировки по сходству со слепком.

    Возвращает два набора: id адресов из панели (`addr:<id>`) и старые id
    слепков. «Требуют проверки» и мусор пропускаются: у них нет слепка, с
    которым можно сравнивать.
    """

    address_ids: list[int] = []
    fingerprint_ids: list[str] = []

    for value in addresses or []:
        text = str(value).strip()

        if not text:
            continue

        if text.lower().startswith("addr:"):
            suffix = text.split(":", 1)[1].strip()

            if suffix.lower() == REVIEW_ADDRESS_ID:
                continue

            try:
                address_ids.append(int(suffix))
            except ValueError:
                continue
        else:
            fingerprint_ids.append(text.lower())

    return address_ids, fingerprint_ids


def _similarity_sql(
    photo_ref: str,
    address_ids: list[int],
    fingerprint_ids: list[str],
) -> tuple[str, list[object]]:
    """
    DINO-сходство фото с выбранным слепком (0…1).

    Берётся максимальный `dino_candidates.score` среди кандидатов последнего
    DONE-вердикта HYBRID, если кандидат принадлежит выбранному адресу. Это
    именно сходство с выбранным слепком, а не ранг 1: фото может быть
    отсортировано к адресу, который DINO поставил вторым.

    Временный режим для проверки фильтра в панели адресов. При пустом выборе
    выражение равно NULL — вызывающий не должен строить такой запрос.
    """

    matches: list[str] = []
    params: list[object] = []

    if address_ids:
        matches.append("af.address_id = ANY(%s)")
        params.append(address_ids)

    if fingerprint_ids:
        matches.append("LOWER(af.fingerprint_id) = ANY(%s)")
        params.append(fingerprint_ids)

    if not matches:
        return "NULL::double precision", []

    latest_run = (
        "SELECT h2.hybrid_run_id FROM public.hybrid_results AS h2 "
        f"WHERE h2.photo_id = {photo_ref}.photo_id AND h2.status = 'DONE' "
        "ORDER BY h2.finished_at DESC NULLS LAST, h2.hybrid_run_id DESC "
        "LIMIT 1"
    )

    sql = (
        "(SELECT max(c.score) FROM public.hybrid_results AS h "
        "JOIN public.dino_candidates AS c "
        "  ON c.run_id = h.dino_run_id "
        "JOIN public.address_fingerprints AS af "
        "  ON af.fingerprint_id = c.fingerprint_id AND af.active "
        "JOIN public.fingerprints AS f "
        "  ON f.fingerprint_id = af.fingerprint_id AND f.active "
        f"WHERE h.photo_id = {photo_ref}.photo_id "
        "  AND h.status = 'DONE' "
        f"  AND h.hybrid_run_id = ({latest_run}) "
        "  AND (" + " OR ".join(matches) + "))"
    )

    return sql, params


def _latest_margin_sql(photo_ref: str) -> str:
    """
    Отрыв лучшего адреса от второго в последнем вердикте HYBRID.

    Уже хранится (`hybrid_results.hybrid_margin`, это разница между лучшим и
    вторым кандидатом DINO). Замер: медиана по корпусу 0.070, а у всех ручных
    исправлений — 0.005–0.014, то есть маленький отрыв и есть признак
    «уверенно, но мимо».
    """

    return (
        "(SELECT h.hybrid_margin FROM public.hybrid_results AS h "
        f"WHERE h.photo_id = {photo_ref}.photo_id AND h.status = 'DONE' "
        "ORDER BY h.finished_at DESC NULLS LAST, h.hybrid_run_id DESC "
        "LIMIT 1)"
    )


def _runner_up_sql(photo_ref: str, column: str) -> str:
    """
    Лучший кандидат ДРУГОГО адреса в последнем вердикте: ближайшая альтернатива.

    Важно: сравнивать с выбранным слепком нельзя по рангу. Гибрид иногда
    выбирает не первый кандидат DINO (ранг 2 может оказаться выбранным), и
    тогда «второй по рангу» — это тот же адрес. Поэтому берём лучший кандидат,
    чей адрес отличается от адреса вердикта.
    """

    chosen = (
        "(SELECT afx.address_id FROM public.address_fingerprints AS afx "
        "WHERE afx.fingerprint_id = h.hybrid_final_id AND afx.active LIMIT 1)"
    )

    return (
        "(SELECT " + column + " FROM public.hybrid_results AS h "
        "JOIN public.dino_candidates AS c ON c.run_id = h.dino_run_id "
        "JOIN public.address_fingerprints AS af "
        "  ON af.fingerprint_id = c.fingerprint_id AND af.active "
        "JOIN public.fingerprints AS f "
        "  ON f.fingerprint_id = af.fingerprint_id AND f.active "
        "JOIN public.address_directory AS ad "
        "  ON ad.address_id = af.address_id AND ad.active "
        f"WHERE h.photo_id = {photo_ref}.photo_id AND h.status = 'DONE' "
        f"  AND af.address_id <> COALESCE({chosen}, -1) "
        "ORDER BY h.finished_at DESC NULLS LAST, h.hybrid_run_id DESC, "
        "         c.score DESC "
        "LIMIT 1)"
    )


def _address_threshold_sql(
    confidence_sql: str,
    margin_sql: str,
    low_score: float | None = None,
    min_margin: float | None = None,
) -> str:
    """
    Условие «совпадению можно верить» для произвольных выражений сходства и отрыва.

    Порог берётся из настроек (`app/hybrid/config.py`); 0 отключает проверку и
    возвращает прежнее поведение. Явное значение нужно предпросмотру: оператор
    подбирает порог и хочет видеть размер корзины **до** сохранения.
    Сравнение подставляется числом: значение провалидировано (0…1), поэтому
    текст SQL от него не зависит.

    Выражения передаются снаружи, потому что те же условия нужны и для
    коррелированных подзапросов (`_address_sql`), и для колонок одного
    соединения LATERAL (`_verdict_source_sql`).

    Оба критерия независимы: можно включить только отрыв, только сходство или
    оба. NULL считается «не знаем» и фото не отбрасывает.
    """

    low = hybrid_config.low_score() if low_score is None else float(low_score)
    min_margin = hybrid_config.min_margin() if min_margin is None else float(min_margin)

    conditions: list[str] = []

    if low > 0:
        conditions.append(f"({confidence_sql} IS NULL OR {confidence_sql} >= {low})")

    if min_margin > 0:
        conditions.append(
            f"({margin_sql} IS NULL OR {margin_sql} >= {float(min_margin)})"
        )

    return " AND ".join(conditions) or "TRUE"


def _address_sql(
    photo_ref: str,
    low_score: float | None = None,
    min_margin: float | None = None,
) -> str:
    """Адрес с учётом порога уверенности: слабое совпадение адреса не даёт."""

    final = _latest_hybrid_final_sql(photo_ref)
    threshold = _address_threshold_sql(
        _latest_confidence_sql(photo_ref),
        _latest_margin_sql(photo_ref),
        low_score,
        min_margin,
    )

    if threshold == "TRUE":
        return final

    # Вердикт арбитража принят без порога (см. _latest_arbitrated_sql).
    return (
        f"(CASE WHEN {threshold} OR {_latest_arbitrated_sql(photo_ref)} "
        f"THEN {final} ELSE NULL END)"
    )


def _dino_fallback_address_sql(photo_ref: str) -> str:
    """
    Запасной адрес для фото, у которых нет ни одного вердикта HYBRID.

    Пока вердикта нет, показывать нечего, кроме лучшего кандидата DINO. В
    корзину «Требуют проверки» такие фото не попадают (там только фото с
    DONE-вердиктом), но запасной адрес остаётся для карточек, открытых по
    photo_id. Как только вердикт появился, запасной путь выключается — даже
    если порог уверенности его не пропустил.
    """

    return (
        "(CASE WHEN NOT EXISTS ("
        "     SELECT 1 FROM public.hybrid_results AS hx "
        f"     WHERE hx.photo_id = {photo_ref}.photo_id AND hx.status = 'DONE'"
        ")"
        # Во время полного пересчёта адресная колонка должна быть пустой:
        # иначе старый/частичный DINO снова показал бы адрес до HYBRID.
        " AND NOT EXISTS ("
        "     SELECT 1 FROM public.dino_batches AS b "
        "     WHERE b.status IN ('PENDING', 'RUNNING')"
        ")"
        " AND NOT EXISTS ("
        "     SELECT 1 FROM public.hybrid_runs AS hr "
        "     WHERE hr.status IN ('PENDING', 'RUNNING')"
        ") THEN ("
        "     SELECT r.dino_best_id FROM public.dino_runs AS r "
        f"     WHERE r.photo_id = {photo_ref}.photo_id AND r.status = 'DONE' "
        "       AND r.dino_best_id IS NOT NULL "
        "     ORDER BY r.finished_at DESC NULLS LAST, r.run_id DESC "
        "     LIMIT 1"
        ") END)"
    )


def _latest_verdict_lateral_sql(photo_ref: str = "p", alias: str = "v") -> str:
    """
    Последний вердикт HYBRID одним обращением: слепок, его сходство и отрыв.

    Раньше эти три величины брались тремя отдельными коррелированными
    подзапросами, и каждый заново проходил одну и ту же цепочку
    `hybrid_results` → `dino_candidates` (rank = 1). Для страницы фото это
    незаметно (LIMIT 50), но панель адресов и подвал считают по всему корпусу.

    Замер на 56 870 фото (рабочая база, ответ сверен до последнего счётчика):
    панель адресов 4.63 с → 1.29 с, подвал 3.45 с → 0.93 с.

    `LEFT JOIN LATERAL`: у фото без вердикта строка должна остаться, иначе оно
    пропадёт из счётчиков.
    """

    return (
        "LEFT JOIN LATERAL ("
        "    SELECT h.hybrid_final_id AS final_id, "
        "           h.hybrid_margin AS margin, "
        "           c.score AS confidence, "
        "           h.arbitrated_at IS NOT NULL AS arbitrated, "
        "           TRUE AS has_verdict "
        "    FROM public.hybrid_results AS h "
        "    LEFT JOIN public.dino_candidates AS c "
        "           ON c.run_id = h.dino_run_id AND c.rank = 1 "
        f"    WHERE h.photo_id = {photo_ref}.photo_id AND h.status = 'DONE' "
        "    ORDER BY h.finished_at DESC NULLS LAST, h.hybrid_run_id DESC "
        "    LIMIT 1"
        f") AS {alias} ON TRUE"
    )


# Карта «слепок → адрес» одним проходом по маленьким таблицам. Отдельная
# MATERIALIZED-выборка нужна потому, что иначе PostgreSQL пересканирует эти
# таблицы на каждое фото: в плане панели адресов было 36 542 последовательных
# сканирования по 140 строк.
#
# Несколько слепков на одном адресе — обычное дело, счётчик адреса их
# суммирует, и группировка этому не мешает (ключ — слепок). Она нужна против
# обратного: если один слепок окажется привязан к двум адресам, без неё фото
# попало бы в оба счётчика и сумма по адресам превысила бы число фото.
# Сейчас привязка 1:1 (38 активных слепков — 38 привязок), но в пору
# тестового этапа слепки и привязки меняются часто.
_ADDRESS_MAP_SQL = """
    SELECT af.fingerprint_id, min(af.address_id) AS address_id
    FROM public.address_fingerprints AS af
    JOIN public.fingerprints AS reg
      ON reg.fingerprint_id = af.fingerprint_id
     AND reg.active
    WHERE af.active
    GROUP BY af.fingerprint_id
"""


def _verdict_source_sql(
    *,
    photo_ref: str = "p",
    alias: str = "v",
    with_qwen: bool = False,
    low_score: float | None = None,
    min_margin: float | None = None,
) -> str:
    """
    Компактная выборка фото для счётчиков: адресный слепок, две даты, клиент.

    Панель адресов и подвал берут из полной `_PHOTO_SELECT` только адрес и даты,
    а она считает на каждое фото ещё подсказку, второй адрес и метаданные QWEN.
    Здесь остаётся ровно нужное, и адрес берётся из одного LATERAL-соединения.

    `addr_fp` — тот же адресный слепок, что у `_address_sql`: порог уверенности
    и отрыва применяется, запасной адрес по DINO — нет. Это важно: запасной
    адрес нужен только для карточки фото (`_PHOTO_BASE`), а распознанным фото
    делает `_recognized_sql` — без запасного пути. Иначе фото без вердикта
    HYBRID попало бы в счётчики адресов, тогда как грид с `recognized_only` его
    там не показывает.

    `has_verdict` отличает обработанное фото с отказом от ещё не прошедшего
    HYBRID; корзина «Требуют проверки» считает только первые.

    `with_qwen` добавляет клиента и бренд QWEN — они нужны панели клиентов и
    режиму «от клиента». Обе величины лежат в одной строке `photo_qwen`,
    поэтому соединение одно.
    """

    threshold = _address_threshold_sql(
        f"{alias}.confidence",
        f"{alias}.margin",
        low_score,
        min_margin,
    )
    qwen_columns = ", q.client AS client, q.brand AS brand" if with_qwen else ""
    qwen_join = (
        "LEFT JOIN public.photo_qwen AS q ON q.photo_id = p.photo_id"
        if with_qwen
        else ""
    )

    return (
        f"SELECT {photo_ref}.photo_id, {photo_ref}.created_at, {photo_ref}.taken_at"
        + qwen_columns
        + f", (CASE WHEN {threshold} OR {alias}.arbitrated THEN {alias}.final_id END) AS addr_fp "
        + f", COALESCE({alias}.has_verdict, FALSE) AS has_verdict "
        + f", {alias}.confidence AS confidence "
        + ", (SELECT pr.plate_number FROM public.photo_regions pr"
        + f" WHERE pr.photo_id = {photo_ref}.photo_id"
        + "   AND pr.kind = 'billboard' AND pr.plate_status = 'DONE' AND pr.plate_number IS NOT NULL"
        + " GROUP BY pr.plate_number"
        + " ORDER BY"
        + "   CASE WHEN (SELECT count(DISTINCT pr2.plate_number) FROM public.photo_regions pr2"
        + f"              WHERE pr2.photo_id = {photo_ref}.photo_id AND pr2.kind='billboard'"
        + "                AND pr2.plate_status='DONE' AND pr2.plate_number IS NOT NULL) > 1"
        + "        THEN max(pr.bbox_x + COALESCE(pr.bbox_w, 0)) END DESC NULLS LAST,"
        + "   max(COALESCE(pr.plate_confidence, 0.0)) DESC,"
        + "   count(*) DESC,"
        + "   max(pr.bbox_x + COALESCE(pr.bbox_w, 0)) DESC NULLS LAST,"
        + "   min(pr.region_id) ASC"
        + " LIMIT 1) AS plate_number "
        + f"FROM public.photos AS {photo_ref} "
        + _latest_verdict_lateral_sql(photo_ref, alias)
        + " "
        + qwen_join
        + " "
        + "WHERE " + _PREVIEW_READY_SQL
    )


def _recognized_sql(
    photo_ref: str = "t",
    low_score: float | None = None,
    min_margin: float | None = None,
    address_expr: str | None = None,
) -> str:
    """
    The single definition of "распознано" used by every read path.

    A photo is recognised when the latest HYBRID verdict has a final id **and
    its confidence is not below the review threshold**, or when an operator set
    a manual address override. Older verdicts cannot keep a photo in the grid
    after a failed re-run. A photo that already has a DONE HYBRID verdict but
    no address (weak or no match) lands in «Требуют проверки» (see
    list_addresses). A photo without a DONE verdict has not been processed yet:
    it is neither in the grid nor in that bucket.

    `address_expr` позволяет подставить готовое выражение адресного слепка
    вместо трёх коррелированных подзапросов: у компактного источника
    (`_verdict_source_sql`) он уже посчитан как `t.addr_fp`. Порог в него
    применён там же, поэтому результат тот же.
    """

    address = (
        address_expr
        if address_expr is not None
        else _address_sql(photo_ref, low_score, min_margin)
    )

    return (
        f"({address} IS NOT NULL OR EXISTS ("
        "SELECT 1 FROM public.photo_address_overrides AS ov "
        f"WHERE ov.photo_id = {photo_ref}.photo_id))"
    )


def _has_done_verdict_sql(photo_ref: str = "p") -> str:
    """
    Есть ли у фото завершённый вердикт HYBRID.

    Корзина «Требуют проверки» — это фото, которые *уже* прошли распознавание,
    но остались без адреса. Фото без DONE-вердикта ещё не распознавались и в
    корзину не входят: иначе при порогах 0/0 она не пустела бы из-за одного
    только ожидания обработки.
    """

    return (
        "EXISTS (SELECT 1 FROM public.hybrid_results AS hv "
        f"WHERE hv.photo_id = {photo_ref}.photo_id AND hv.status = 'DONE')"
    )


# Address comes from the recognition pipeline: the latest HYBRID verdict. The
# DINO fallback is used only when the photo has no DONE HYBRID row at all.
# `client` comes from the parallel QWEN metadata.
#
# Замечание: сейчас все вызывающие передают recognized_only=True, поэтому
# фото без вердикта HYBRID до этой выборки не доходят и запасной путь по
# DINO не срабатывает. Он понадобится корзине «Требуют проверки», где такие фото
# как раз и показываются (см. docs/hybrid.txt).
# Фото видно в гриде и в счётчиках адресов только после того, как для него
# готово превью. Так «Обновление базы» наполняет галерею по мере создания
# превью, а не сразу после инспектора: до превью плитка была бы пустой
# заглушкой, а счётчики «Требуют проверки» росли бы на фото, которое ещё
# нельзя посмотреть. Битый исходник превью не получает и в выдаче не
# появляется — он виден в отчёте о превью.
_PREVIEW_READY_SQL = """
    EXISTS (
        SELECT 1 FROM public.photo_previews AS v
        WHERE v.photo_id = p.photo_id
    )
"""

_PHOTO_BASE = """
    SELECT
        p.photo_id        AS photo_id,
        p.filename        AS filename,
        p.width           AS width,
        p.height          AS height,
        p.container_format AS container_format,
        COALESCE(
            """ + _address_sql("p") + """,
            """ + _dino_fallback_address_sql("p") + """
        ) AS address,
        -- Что предложил бы DINO/HYBRID без порога: показывается в карточке
        -- фото из «Требуют проверки», чтобы человек видел автоматический
        -- вариант и мог его принять или отвергнуть.
        """ + _latest_hybrid_final_sql("p") + """ AS suggested_fingerprint,
        q.client AS client,
        q.brand AS brand,
        q.category AS category,
        q.status AS qwen_status,
        (q.description IS NOT NULL AND btrim(q.description) <> '')
            AS qwen_described,
        -- Откуда взялось описание: 'crop' — модель читала кроп щита (в ledger
        -- регионов есть ОСМЫСЛЕННЫЙ разбор), 'full' — полный кадр. В гриде это
        -- зелёный и голубой значки (владелец, 21.11.2026). Пустое описание —
        -- NULL: значка нет, показывается серый «нет описания».
        CASE
            WHEN q.description IS NULL OR btrim(q.description) = '' THEN NULL
            WHEN EXISTS (
                SELECT 1 FROM public.photo_regions AS r
                WHERE r.photo_id = p.photo_id
                  AND r.qwen_status = 'DONE'
                  AND (
                      coalesce(r.qwen_fields ->> 'description', '') <> ''
                      OR coalesce(r.qwen_fields ->> 'client', '') <> ''
                      OR coalesce(r.qwen_fields ->> 'brand', '') <> ''
                      OR coalesce(r.qwen_fields ->> 'category', '') <> ''
                      OR jsonb_array_length(
                             CASE
                                 WHEN jsonb_typeof(r.qwen_fields -> 'tags') = 'array'
                                 THEN r.qwen_fields -> 'tags'
                                 ELSE '[]'::jsonb
                             END
                         ) > 0
                  )
            ) THEN 'crop'
            ELSE 'full'
        END AS qwen_source,
        -- Есть ли кроп щита: без него «Похожие» искать не по чему (индекс
        -- CLIP строится по billboard-кропам). Кнопка в гриде гаснет, чтобы
        -- вместо красной ошибки 404 была подсказка «щит не найден».
        EXISTS (
            SELECT 1 FROM public.photo_regions AS br
            WHERE br.photo_id = p.photo_id
              AND br.kind = 'billboard'
        ) AS has_billboard_crop,
        p.created_at AS created_at,
        p.taken_at AS taken_at,
        p.size_bytes AS size_bytes,
        p.source_path AS source_path,
        """ + _latest_confidence_sql("p") + """ AS confidence,
        """ + _latest_margin_sql("p") + """ AS margin,
        """ + _runner_up_sql("p", "COALESCE(ad.simple_address, ad.legal_address)") + """ AS runner_up_address,
        """ + _runner_up_sql("p", "c.score") + """ AS runner_up_score,
        -- Номер таблички «Разр. № …» (OCR): один лучший DONE-номер на фото.
        pp.plate_number AS plate_number,
        -- Какому адресу номер принадлежит по справочнику: короткое имя
        -- (simple_address, иначе legal_address); несколько владельцев — через
        -- запятую. NULL — номера нет или он не закреплён за адресом.
        (
            SELECT string_agg(
                DISTINCT COALESCE(ad.simple_address, ad.legal_address),
                ', ' ORDER BY COALESCE(ad.simple_address, ad.legal_address)
            )
            FROM public.address_directory AS ad
            WHERE ad.active
              AND pp.plate_number IS NOT NULL
              AND btrim(COALESCE(ad.number, '')) = pp.plate_number
        ) AS plate_address_name
    FROM public.photos AS p
    LEFT JOIN public.photo_qwen AS q ON q.photo_id = p.photo_id
    LEFT JOIN LATERAL (
        WITH aggregated AS (
            SELECT pr.photo_id,
                   pr.plate_number,
                   max(COALESCE(pr.plate_confidence, 0.0)) AS plate_confidence,
                   count(*) AS region_count,
                   max(pr.bbox_x + COALESCE(pr.bbox_w, 0)) AS right_edge,
                   min(pr.region_id) AS first_region_id
            FROM public.photo_regions AS pr
            WHERE pr.photo_id = p.photo_id
              AND pr.kind = 'billboard'
              AND pr.plate_status = 'DONE'
              AND pr.plate_number IS NOT NULL
            GROUP BY pr.photo_id, pr.plate_number
        ),
        counts AS (
            SELECT photo_id, count(DISTINCT plate_number) AS plate_options
            FROM aggregated
            GROUP BY photo_id
        ),
        ranked AS (
            SELECT a.photo_id,
                   a.plate_number,
                   row_number() OVER (
                       PARTITION BY a.photo_id
                       ORDER BY
                           CASE WHEN c.plate_options > 1 THEN a.right_edge END DESC NULLS LAST,
                           a.plate_confidence DESC,
                           a.region_count DESC,
                           a.right_edge DESC NULLS LAST,
                           a.first_region_id ASC
                   ) AS rank
            FROM aggregated AS a
            JOIN counts AS c USING (photo_id)
        )
        SELECT plate_number FROM ranked WHERE rank = 1
    ) AS pp ON TRUE
    WHERE """ + _PREVIEW_READY_SQL + """
"""

# The recognised id (t.address) is resolved to the directory names in an outer
# query: the id is computed above, so it cannot be joined inside the same
# SELECT. Photos without a mapping read back with NULL names.
_PHOTO_DERIVED = """
    SELECT
        t.*,
        COALESCE(od.legal_address, d.legal_address) AS legal_address,
        COALESCE(od.simple_address, d.simple_address) AS simple_address,
        COALESCE(sd.simple_address, sd.legal_address) AS suggested_address
    FROM (""" + _PHOTO_BASE + """) AS t
    LEFT JOIN public.address_fingerprints AS f
           ON f.fingerprint_id = t.address
          AND f.active
    -- Архивный слепок не участвует и в отображении: имя адреса не подставляем.
    LEFT JOIN public.fingerprints AS reg
           ON reg.fingerprint_id = f.fingerprint_id
          AND reg.active
    LEFT JOIN public.address_directory AS d
           ON reg.fingerprint_id IS NOT NULL
          AND d.address_id = f.address_id
          AND d.active
    LEFT JOIN public.photo_address_overrides AS ov
           ON ov.photo_id = t.photo_id
    LEFT JOIN public.address_directory AS od
           ON od.address_id = ov.address_id
          AND od.active
    -- Предложенный (но не принятый) адрес: тот же справочник, отдельный join.
    LEFT JOIN public.address_fingerprints AS sf
           ON sf.fingerprint_id = t.suggested_fingerprint
          AND sf.active
    LEFT JOIN public.fingerprints AS sreg
           ON sreg.fingerprint_id = sf.fingerprint_id
          AND sreg.active
    LEFT JOIN public.address_directory AS sd
           ON sd.address_id = sf.address_id
          AND sd.active
"""

_PHOTO_SELECT = (
    "SELECT photo_id, filename, width, height, container_format, "
    "address, client, brand, category, created_at, taken_at, size_bytes, source_path, "
    "legal_address, simple_address, qwen_status, qwen_described, confidence, "
    "suggested_fingerprint, suggested_address, margin, runner_up_address, runner_up_score, "
    "qwen_source, has_billboard_crop, plate_number, plate_address_name "
    "FROM (" + _PHOTO_DERIVED + ") AS t"
)


def originals_health() -> dict:
    """
    Корни оригиналов: подключён ли том и сколько записей на него ссылается.

    Нужно техническому разделу: когда том отмонтирован, у половины грида
    «оригинал недоступен», и по одной карточке не понять, что дело в диске, а не
    в файлах. Перебора файлов здесь нет — `is_dir()` по самим корням и по одному
    `count(*)` на корень, поэтому ответ пригоден для HTTP-запроса; полный
    пофайловый обход остаётся за `scripts/check_originals.py` (57 тыс. `stat` в
    обработчике делать нечего).

    Абсолютные пути корней попадают в ответ: это технический раздел, где такие
    же пути уже показывает «Бэкапы» (scope `read`).
    """

    roots = list(ORIGINALS_ROOTS)

    if not roots:
        return {
            "configured": False,
            "roots": [],
            "total_photos": 0,
            "outside_roots": 0,
            "unavailable_roots": 0,
        }

    # Параметрами уходят значения; подставляется только постоянный шаблон
    # условия, повторённый по числу корней.
    clause = " OR ".join(
        ["source_path = %s OR starts_with(source_path, %s)"] * len(roots)
    )
    params = [
        value
        for root in roots
        for value in (str(root), str(root).rstrip("/") + "/")
    ]

    with get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM public.photos")
        total = int(cur.fetchone()[0])

        cur.execute(f"SELECT count(*) FROM public.photos WHERE {clause}", params)
        inside = int(cur.fetchone()[0])

        per_root: list[int] = []
        for root in roots:
            cur.execute(
                "SELECT count(*) FROM public.photos"
                " WHERE source_path = %s OR starts_with(source_path, %s)",
                (str(root), str(root).rstrip("/") + "/"),
            )
            per_root.append(int(cur.fetchone()[0]))

    entries = []
    for root, photos in zip(roots, per_root):
        try:
            available = root.is_dir()
        except OSError:
            available = False
        entries.append(
            {
                "path": str(root),
                "label": root.name or "Исходники",
                "available": available,
                "photos": photos,
            }
        )

    return {
        "configured": True,
        "roots": entries,
        "total_photos": total,
        "outside_roots": total - inside,
        "unavailable_roots": sum(1 for entry in entries if not entry["available"]),
    }


def _photo_row(row) -> PhotoSummary:
    return PhotoSummary(
        photo_id=row[0],
        filename=row[1],
        width=row[2],
        height=row[3],
        container_format=row[4],
        address=row[5],
        client=row[6],
        brand=row[7],
        category=row[8],
        created_at=row[9],
        taken_at=row[10],
        size_bytes=row[11],
        source_directory=display_source_directory(row[12]) if row[12] else "",
        source_root=source_root_label(row[12]) if row[12] else "",
        legal_address=row[13],
        simple_address=row[14],
        qwen_status=row[15],
        qwen_described=bool(row[16]) if row[16] is not None else None,
        confidence=float(row[17]) if row[17] is not None else None,
        suggested_fingerprint=row[18],
        suggested_address=row[19],
        margin=float(row[20]) if row[20] is not None else None,
        runner_up_address=row[21],
        runner_up_score=float(row[22]) if row[22] is not None else None,
        # 'crop' | 'full' | None — зелёный/голубой/без значка в гриде.
        qwen_source=row[23],
        # Кроп щита есть — «Похожие» работает; нет — кнопка погашена.
        has_billboard_crop=bool(row[24]),
        # Номер таблички «Разр. № …» (OCR); какому адресу он принадлежит.
        plate_number=(str(row[25]) if len(row) > 25 and row[25] else None),
        plate_address_name=(str(row[26]) if len(row) > 26 and row[26] else None),
        # Дополнительный столбец есть только у временной сортировки по
        # сходству с выбранным слепком; в остальных запросах его нет.
        similarity=(
            float(row[27])
            if len(row) > 27 and row[27] is not None
            else None
        ),
    )


# Сортировка выдачи: ключи те же, что в меню грида.
#
# Раньше порядок задавал клиент, пересортировывая уже загруженные страницы:
# сервер отдавал их по photo_id, поэтому догруженная страница вставала в
# середину списка. Теперь ключ уходит на сервер, а страницы продолжаются
# курсором по тому же ключу.
_SORT_EXPRESSIONS = {
    "photo_id": "t.photo_id",
    "filename": "t.filename",
    "address": (
        "COALESCE(NULLIF(btrim(t.simple_address), ''), t.legal_address,"
        " t.address, '')"
    ),
    "client": "COALESCE(t.client, '')",
    "date": "COALESCE(t.taken_at, t.created_at)",
    # Временный ключ: порядок задаётся отдельным выражением в list_photos,
    # потому что сходство зависит от выбранного адреса. Здесь — безопасное
    # значение на случай прямого вызова sort_expression().
    "similarity": "t.confidence",
}

SORT_KEYS = tuple(_SORT_EXPRESSIONS)


def sort_expression(sort: str) -> str:
    """ORDER BY-выражение для ключа сортировки (с подстановкой по умолчанию)."""

    return _SORT_EXPRESSIONS.get(sort, _SORT_EXPRESSIONS["photo_id"])


def encode_cursor(value, photo_id: str) -> str:
    """
    Курсор страницы: значение ключа сортировки и photo_id.

    Только photo_id, как раньше, годится лишь для сортировки по нему: при
    сортировке по дате или адресу граница страницы проходит по значению ключа,
    и одного идентификатора для продолжения недостаточно.
    """

    import base64
    import json as _json

    if isinstance(value, datetime):
        value = value.isoformat(sep=" ", timespec="microseconds")

    payload = _json.dumps({"v": value, "id": photo_id}, ensure_ascii=False)
    return base64.urlsafe_b64encode(payload.encode()).decode()


def decode_cursor(cursor: str):
    """Обратная операция; при мусоре возвращает None (страница начнётся с начала)."""

    import base64
    import json as _json

    try:
        raw = base64.urlsafe_b64decode(cursor.encode()).decode()
        data = _json.loads(raw)
    except Exception:  # noqa: BLE001 - курсор приходит от клиента
        return None

    if not isinstance(data, dict) or "id" not in data:
        return None

    return data.get("v"), str(data["id"])


def _unresolved_filter_sql(address_ref: str, reason: str | None = None) -> str:
    """
    Фото с низкой уверенностью, где номер таблички не помог.

    Условие одно на всю корзину: у фото есть завершённый вердикт, DINO-сходство
    ниже порога и НЕТ таблички, чей номер в справочнике принадлежит тому же
    адресу, что назначен фото (ручная правка сильнее вердикта). Так сюда
    попадают все причины сразу: номера нет, номера нет в пуле, номер не
    сходится с вердиктом, номер есть, а адрес не назначен.
    """

    # Тот же адрес фото, что у `_address_ids_clause`: ручная правка сильнее
    # распознанного слепка.
    photo_address = (
        "COALESCE("
        "  (SELECT ov.address_id FROM public.photo_address_overrides AS ov"
        "   WHERE ov.photo_id = t.photo_id),"
        "  (SELECT af.address_id FROM public.address_fingerprints AS af"
        "   WHERE af.active"
        f"     AND LOWER(af.fingerprint_id) = LOWER({address_ref})"
        "   LIMIT 1))"
    )

    # Один выбранный номер на фото (photo_plate: DONE, лучшая уверенность/
    # частота). Не «любой регион»: иначе расходится с Hybrid и панелью.
    plate_exists = (
        "EXISTS (SELECT 1 FROM public.photo_plate AS pp"
        " WHERE pp.photo_id = t.photo_id)"
    )
    plate_in_pool = (
        "EXISTS (SELECT 1 FROM public.photo_plate AS pp"
        " JOIN public.address_directory AS d"
        "   ON btrim(COALESCE(d.number, '')) = pp.plate_number AND d.active"
        " WHERE pp.photo_id = t.photo_id)"
    )
    plate_confirms = (
        "EXISTS (SELECT 1 FROM public.photo_plate AS pp"
        " JOIN public.address_directory AS d"
        "   ON btrim(COALESCE(d.number, '')) = pp.plate_number AND d.active"
        " WHERE pp.photo_id = t.photo_id"
        f"  AND d.address_id = {photo_address})"
    )

    # Та же классификация, что у подкорзин панели:
    #   no_number -> номера нет;
    #   number_not_in_pool -> номер есть, но не в справочнике;
    #   number_unmapped -> номер в справочнике, адрес не назначен;
    #   number_mismatch -> номер в справочнике, но адрес другой.
    # Адрес есть, а номер не читается или его нет в пуле, — фото распознано
    # и в корзину не попадает (владелец, 06.12.2026).
    override_exists = (
        "EXISTS (SELECT 1 FROM public.photo_address_overrides AS ov"
        " WHERE ov.photo_id = t.photo_id)"
    )
    # Подкорзина «без номера» в панели отбирается по очень низкой уверенности
    # (плюс разногласие с серией, которое считается только на сервере панели).
    confidence_sql = (
        "(SELECT c.score FROM public.hybrid_results AS h"
        " LEFT JOIN public.dino_candidates AS c"
        "        ON c.run_id = h.dino_run_id AND c.rank = 1"
        " WHERE h.photo_id = t.photo_id AND h.status = 'DONE'"
        " ORDER BY h.finished_at DESC NULLS LAST, h.hybrid_run_id DESC"
        " LIMIT 1)"
    )
    very_low = unresolved_very_low_confidence()

    billboard_exists = (
        "EXISTS (SELECT 1 FROM public.photo_regions AS pr"
        " WHERE pr.photo_id = t.photo_id AND pr.kind = 'billboard')"
    )

    reason_sql = {
        "no_number": (
            f"NOT {plate_exists} AND NOT {override_exists}"
            f" AND {billboard_exists}"
            f" AND COALESCE({confidence_sql}, 0) < {very_low}"
        ),
        "number_not_in_pool": (
            f"{photo_address} IS NULL AND {plate_exists} AND NOT {plate_in_pool}"
        ),
        "number_unmapped": f"{photo_address} IS NULL AND {plate_in_pool}",
        "number_mismatch": (
            f"{photo_address} IS NOT NULL AND {plate_in_pool} AND NOT {plate_confirms}"
        ),
    }

    base = (
        f"(({reason_sql['no_number']})"
        f" OR ({photo_address} IS NULL AND {plate_exists})"
        f" OR ({plate_in_pool} AND NOT {plate_confirms}))"
    )
    reason_part = f" AND ({reason_sql[reason]})" if reason else ""

    confidence_sql = (
        "(SELECT c.score FROM public.hybrid_results AS h"
        " LEFT JOIN public.dino_candidates AS c"
        "        ON c.run_id = h.dino_run_id AND c.rank = 1"
        " WHERE h.photo_id = t.photo_id AND h.status = 'DONE'"
        " ORDER BY h.finished_at DESC NULLS LAST, h.hybrid_run_id DESC"
        " LIMIT 1)"
    )
    margin_sql = (
        "(SELECT h.hybrid_margin FROM public.hybrid_results AS h"
        " WHERE h.photo_id = t.photo_id AND h.status = 'DONE'"
        " ORDER BY h.finished_at DESC NULLS LAST, h.hybrid_run_id DESC"
        " LIMIT 1)"
    )

    # «Нет вероятного кандидата, изкая уверенность, малый разрыв между
    # кандидатами» → «Нераспознанное» (если номер таблички не подтверждает
    # адрес, см. `base`). Достаточно любого признака.
    weakness = (
        "("
        + _latest_hybrid_final_sql("t") + " IS NULL"
        + " OR COALESCE(" + confidence_sql + ", 0) < %s"
        + " OR COALESCE(" + margin_sql + ", 0) < %s"
        + ")"
    )

    return (
        "("
        + _has_done_verdict_sql("t")
        + " AND "
        + weakness
        + " AND "
        + base
        + reason_part
        + ")"
    )


def _expand_basket_pairs(numeric_ids) -> list[int]:
    """
    «Дабл»-стороны: фото стороны видно в корзине каждого формата стороны.

    Экран и соседний щит/призматрон стоят в одном кадре, поэтому распознанное
    фото экрана принадлежит и корзине щита той же стороны (и наоборот).
    Пары заданы в overload-правилах арбитража (`app/hybrid/overloads.py`).
    """

    from app.hybrid.overloads import DOUBLE_BASKET_PAIRS

    expanded = {int(x) for x in numeric_ids}
    for address_id in list(expanded):
        expanded |= DOUBLE_BASKET_PAIRS.get(address_id, set())
    return sorted(expanded)


def _address_ids_clause(address_ref: str) -> str:
    """
    Фото относятся к одному из юридических адресов (по id).

    Ручное переопределение сильнее распознанного слепка; архивные слепки не
    участвуют. Один и тот же текст нужен и выбранным адресам, и области группы
    верхней панели, поэтому он вынесен сюда.
    """

    return (
        "(EXISTS ("
        "   SELECT 1 FROM public.photo_address_overrides AS ov"
        "   JOIN public.address_directory AS od"
        "     ON od.address_id = ov.address_id AND od.active"
        "   WHERE ov.photo_id = t.photo_id"
        "     AND ov.address_id = ANY(%s))"
        " OR (NOT EXISTS ("
        "   SELECT 1 FROM public.photo_address_overrides AS ov2"
        "   JOIN public.address_directory AS od2"
        "     ON od2.address_id = ov2.address_id AND od2.active"
        "   WHERE ov2.photo_id = t.photo_id)"
        "  AND EXISTS ("
        "   SELECT 1 FROM public.address_fingerprints AS af"
        "   JOIN public.fingerprints AS reg"
        "     ON reg.fingerprint_id = af.fingerprint_id"
        "    AND reg.active"
        "   JOIN public.address_directory AS d"
        "     ON d.address_id = af.address_id AND d.active"
        "   WHERE af.address_id = ANY(%s) AND af.active"
        "     AND LOWER(af.fingerprint_id) = LOWER(" + address_ref + "))))"
    )


def _photo_where(
    *,
    cursor: str | None = None,
    sort: str = "photo_id",
    order: str = "asc",
    query: str | None = None,
    addresses: list[str] | None = None,
    clients: list[str] | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    date_mode: str = "upload",
    collection_id: int | None = None,
    ids: list[str] | None = None,
    brand: str | None = None,
    tag: str | None = None,
    category: str | None = None,
    recognized_only: bool = False,
    combine: str = "union",
    address_expr: str | None = None,
    group_addresses: list[str] | None = None,
    no_number: bool = False,
    no_crop: bool = False,
    no_description: bool = False,
) -> tuple[str, list[object]]:
    """
    WHERE-часть запроса фото и её параметры.

    Вынесена из `list_photos`, чтобы счётчик «За период N фото» использовал
    ровно те же условия, что и сам грид: иначе подпись и выдача расходятся.
    Курсор сюда передаётся только для постраничного продолжения; счётчик
    вызывает функцию с `cursor=None`.

    ``group_addresses`` — адреса закладки верхней панели. Это ОБЛАСТЬ (AND), а
    не выбранное значение: иначе в режиме объединения группа складывалась по
    ИЛИ с брендом и тегом, и любой структурный фильтр при активной подборке
    показывал всю подборку (владелец, 29.10.2026).
    """

    if date_mode not in {"upload", "capture"}:
        raise ValueError("date_mode must be 'upload' or 'capture'")

    if combine not in {"union", "address", "client"}:
        raise ValueError("combine must be 'union', 'address' or 'client'")

    date_column = "t.taken_at" if date_mode == "capture" else "t.created_at"
    # Адресный слепок фото: у полной выборки это столбец `t.address`, у
    # компактного источника — `t.addr_fp` (то же значение, порог применён там).
    address_ref = address_expr if address_expr is not None else "t.address"

    clauses: list[str] = []
    params: list[object] = []
    # Теги (адреса, клиенты, бренд, тег, категория) складываются по ИЛИ:
    # выбранный бренд не сужает выбранных клиентов, а добавляет их фото.
    # Свободный текст, даты и «только распознанные» остаются отдельными
    # условиями И.
    tag_clauses: list[str] = []

    if not ids and cursor:
        if sort == "similarity":
            # У временной сортировки нет уникального значения в строке:
            # страница продолжается смещением (`sim:N`), как у ранжированной
            # выдачи. Сравнение по значению здесь не строится.
            pass
        elif sort == "photo_id":
            # По умолчанию страница продолжается по photo_id — как раньше.
            clauses.append(
                "t.photo_id > %s" if order == "asc" else "t.photo_id < %s"
            )
            params.append(cursor)
        else:
            decoded = decode_cursor(cursor)

            if decoded is not None:
                value, last_id = decoded
                expression = sort_expression(sort)
                comparator = ">" if order == "asc" else "<"
                # Ключ сортировки не уникален: границу задаёт пара
                # (значение ключа, photo_id), иначе строки на границе
                # страниц повторялись бы или терялись.
                cast = "%s::timestamp" if sort == "date" else "%s::text"
                clauses.append(
                    f"(({expression}), t.photo_id) {comparator}"
                    f" ({cast}, %s::text)"
                )
                params.extend([value, last_id])

    if query:
        like = f"%{query}%"
        # Split by relation so each predicate can use its trigram GIN index
        # (schema/014): a multi-relation OR spanning photos and photo_qwen
        # cannot be pushed into index scans, but a UNION of per-table lookups
        # can (BitmapOr on photo_qwen). `address` is a computed column and
        # stays as a plain ILIKE on the outer query. `tags` is a JSONB array
        # (schema/007); the CASE keeps jsonb_array_elements_text from raising
        # on a NULL or a non-array value that a manual edit could leave behind.
        #
        # Client and brand are also matched through the alias dictionary
        # (schema/035): typing the canonical name finds the raw spellings QWEN
        # invented (and vice versa is not needed - the raw value is stored).
        clauses.append(
            "(t.photo_id IN ("
            "  SELECT photo_id FROM public.photos WHERE filename ILIKE %s "
            "  UNION "
            "  SELECT photo_id FROM public.photo_qwen "
            "  WHERE (client ILIKE %s "
            "         OR client IN (SELECT alias FROM public.client_aliases "
            "                       WHERE kind = 'client' AND canonical ILIKE %s)"
            "         OR brand ILIKE %s "
            "         OR brand IN (SELECT alias FROM public.client_aliases "
            "                      WHERE kind = 'brand' AND canonical ILIKE %s)"
            "         OR category ILIKE %s OR description ILIKE %s "
            "         OR EXISTS (SELECT 1 FROM jsonb_array_elements_text("
            "              CASE WHEN jsonb_typeof(tags) = 'array' THEN tags END"
            "            ) AS tag WHERE tag ILIKE %s))"
            ") OR t.address ILIKE %s"
            " OR t.legal_address ILIKE %s OR t.simple_address ILIKE %s)"
        )
        params.extend([like] * 11)

    address_parts: list[str] = []
    address_params: list[object] = []

    if addresses:
        # The panel sends ``addr:<address_id>`` — a legal address may have
        # several active fingerprints. Legacy fingerprint ids stay supported
        # for old collections and saved searches. A manual override wins over
        # the recognised id; archived fingerprints never match.
        #
        # Значения собираются в ДВА набора, а не в блок на каждое значение:
        # у группы «Видеоэкраны» 95 адресов, и прежняя форма давала 190
        # коррелированных подзапросов и 72 КБ SQL — счётчик по корпусу
        # (56 934 фото) считался ~100 с, страница — ~5 с (аудит 28.10.2026).
        # Логика та же: OR по значениям, а `NOT EXISTS (переопределение)` от
        # значения не зависит, поэтому выносится за скобки.
        numeric_ids: list[int] = []
        fingerprint_values: list[str] = []

        for value in addresses:
            text = str(value).strip()

            if text.lower().startswith("addr:"):
                suffix = text.split(":", 1)[1].strip()

                if suffix.lower().split(":", 1)[0] == UNRESOLVED_ADDRESS_ID:
                    # «Нераспознанные» (тестовый режим): низкая уверенность и
                    # номер таблички не подтвердил назначенный адрес. После
                    # двоеточия может быть причина (подкорзина).
                    reason = (
                        suffix.split(":", 1)[1].strip().lower()
                        if ":" in suffix
                        else None
                    )

                    if reason is not None and reason not in UNRESOLVED_REASONS:
                        # Неизвестная причина — пустая выборка, а не «всё».
                        address_parts.append("FALSE")
                        continue

                    address_parts.append(
                        _unresolved_filter_sql(address_ref, reason=reason)
                    )
                    address_params.append(unresolved_low_confidence())
                    address_params.append(_unresolved_min_margin())
                    continue

                if suffix.lower() == REVIEW_ADDRESS_ID:
                    # «Требуют проверки»: фото, которые уже прошли HYBRID, но
                    # не получили адреса (слабое совпадение или отсутствие
                    # совпадения). Ещё не обработанные фото сюда не входят —
                    # они просто ждут распознавания. Ручное переопределение
                    # выводит фото отсюда.
                    address_parts.append(
                        "("
                        "NOT " + _recognized_sql("t", address_expr=address_expr)
                        + " AND " + _has_done_verdict_sql("t")
                        + ")"
                    )
                    continue

                try:
                    numeric_ids.append(int(suffix))
                except ValueError:
                    # Never silently drop a malformed value: with address
                    # priority it would turn into "no filter" and show ALL
                    # photos. A false predicate yields an empty page instead.
                    address_parts.append("FALSE")
                continue

            fingerprint_values.append(text.lower())

        if numeric_ids:
            numeric_ids = _expand_basket_pairs(numeric_ids)
            address_parts.append(_address_ids_clause(address_ref))
            address_params.extend([numeric_ids, numeric_ids])

        if fingerprint_values:
            address_parts.append(
                "(EXISTS ("
                "   SELECT 1 FROM public.photo_address_overrides AS ov"
                "   JOIN public.address_fingerprints AS af"
                "     ON af.address_id = ov.address_id AND af.active"
                "   JOIN public.fingerprints AS reg"
                "     ON reg.fingerprint_id = af.fingerprint_id AND reg.active"
                "   JOIN public.address_directory AS od"
                "     ON od.address_id = af.address_id AND od.active"
                "   WHERE ov.photo_id = t.photo_id"
                "     AND LOWER(af.fingerprint_id) = ANY(%s))"
                " OR (NOT EXISTS ("
                "   SELECT 1 FROM public.photo_address_overrides AS ov2"
                "   JOIN public.address_directory AS od2"
                "     ON od2.address_id = ov2.address_id AND od2.active"
                "   WHERE ov2.photo_id = t.photo_id)"
                "  AND EXISTS ("
                "   SELECT 1 FROM public.address_fingerprints AS af2"
                "   JOIN public.fingerprints AS reg2"
                "     ON reg2.fingerprint_id = af2.fingerprint_id"
                "    AND reg2.active"
                "   JOIN public.address_directory AS d2"
                "     ON d2.address_id = af2.address_id AND d2.active"
                "   WHERE LOWER(af2.fingerprint_id) = ANY(%s)"
                "     AND af2.active"
                "     AND LOWER(" + address_ref + ") = LOWER(af2.fingerprint_id))))"
            )
            address_params.extend([fingerprint_values, fingerprint_values])

    # Область группы: фото должны принадлежать одному из её адресов. В отличие
    # от выбранных адресов, это условие И, а не альтернатива тегам.
    scope_parts: list[str] = []
    scope_params: list[object] = []

    if group_addresses:
        scope_ids: list[int] = []
        scope_fingerprints: list[str] = []

        for value in group_addresses:
            text = str(value).strip()

            if not text:
                continue

            if text.lower().startswith("addr:"):
                suffix = text.split(":", 1)[1].strip()

                try:
                    scope_ids.append(int(suffix))
                except ValueError:
                    # Мусор в области не должен превращаться в «всё подряд».
                    scope_parts.append("FALSE")
            else:
                scope_fingerprints.append(text.lower())

        if scope_ids:
            scope_ids = _expand_basket_pairs(scope_ids)
            scope_parts.append(_address_ids_clause(address_ref))
            scope_params.extend([scope_ids, scope_ids])

        if scope_fingerprints:
            scope_parts.append(
                "(EXISTS ("
                "   SELECT 1 FROM public.address_fingerprints AS saf"
                "   JOIN public.fingerprints AS sreg"
                "     ON sreg.fingerprint_id = saf.fingerprint_id"
                "    AND sreg.active"
                "   JOIN public.address_directory AS sd"
                "     ON sd.address_id = saf.address_id AND sd.active"
                "   WHERE saf.active"
                "     AND LOWER(saf.fingerprint_id) = ANY(%s)))"
            )
            scope_params.append(scope_fingerprints)

    client_parts: list[str] = []
    client_params: list[object] = []

    if clients:
        # Exact value (case-insensitive), not a substring: selecting «СТС»
        # must not also pull a client whose name merely contains «стс».
        # A raw spelling is folded through the alias dictionary to the chosen
        # canonical client. `kind = 'client'`: the dictionary also holds
        # brands, and a brand alias must not pull photos by their client.
        for value in clients:
            client_parts.append(
                "(LOWER(t.client) = LOWER(%s) OR EXISTS ("
                "SELECT 1 FROM public.client_aliases AS ca "
                "WHERE LOWER(ca.alias) = LOWER(t.client) "
                "  AND ca.kind = 'client' "
                "  AND LOWER(ca.canonical) = LOWER(%s)))"
            )
            client_params.extend([value, value])

    other_clauses: list[str] = []
    other_params: list[object] = []

    if brand:
        # Бренды нормализуются так же, как клиенты: выбор канонического
        # названия находит и сырые написания из словаря алиасов.
        other_clauses.append(
            "(LOWER(t.brand) = LOWER(%s) OR EXISTS ("
            "SELECT 1 FROM public.client_aliases AS ca "
            "WHERE LOWER(ca.alias) = LOWER(t.brand) "
            "  AND ca.kind = 'brand' "
            "  AND LOWER(ca.canonical) = LOWER(%s)))"
        )
        other_params.extend([brand, brand])

    if category:
        other_clauses.append("LOWER(t.category) = LOWER(%s)")
        other_params.append(category)

    if tag:
        other_clauses.append(
            "EXISTS ("
            "  SELECT 1 FROM public.photo_qwen AS qq"
            "  CROSS JOIN LATERAL jsonb_array_elements_text("
            "    CASE WHEN jsonb_typeof(qq.tags) = 'array' THEN qq.tags END"
            "  ) AS item"
            "  WHERE qq.photo_id = t.photo_id"
            "    AND LOWER(item) = LOWER(%s))"
        )
        other_params.append(tag)

    address_clause = (
        "(" + " OR ".join(address_parts) + ")" if address_parts else None
    )
    client_clause = (
        "(" + " OR ".join(client_parts) + ")" if client_parts else None
    )

    # union — все теги альтернативы; address/client — приоритетная сторона
    # задаёт вселенную, остальные теги объединяются внутри неё.
    if combine == "address" and address_clause:
        inner = ([client_clause] if client_clause else []) + other_clauses

        if inner:
            clauses.append(
                "(" + address_clause + " AND (" + " OR ".join(inner) + "))"
            )
            params.extend(address_params + client_params + other_params)
        else:
            clauses.append(address_clause)
            params.extend(address_params)
    elif combine == "client" and client_clause:
        inner = ([address_clause] if address_clause else []) + other_clauses

        if inner:
            clauses.append(
                "(" + client_clause + " AND (" + " OR ".join(inner) + "))"
            )
            params.extend(client_params + address_params + other_params)
        else:
            clauses.append(client_clause)
            params.extend(client_params)
    else:
        parts = (
            ([address_clause] if address_clause else [])
            + ([client_clause] if client_clause else [])
            + other_clauses
        )

        if parts:
            clauses.append("(" + " OR ".join(parts) + ")")
            params.extend(address_params + client_params + other_params)

    if scope_parts:
        clauses.append("(" + " OR ".join(scope_parts) + ")")
        params.extend(scope_params)

    if date_from:
        clauses.append(f"{date_column} >= %s::date")
        params.append(date_from)

    if date_to:
        clauses.append(f"{date_column} < (%s::date + interval '1 day')")
        params.append(date_to)

    if collection_id is not None:
        clauses.append(
            "t.photo_id IN ("
            "SELECT member_value FROM public.collection_members "
            "WHERE collection_id = %s AND member_type = 'photo')"
        )
        params.append(collection_id)

    if ids:
        clauses.append("t.photo_id = ANY(%s)")
        params.append(list(ids))

    # Корзины «Требуют проверки» и «Нераспознанные» выбирают ровно те фото,
    # которые НЕ распознаны, поэтому вместе с recognized_only они дали бы
    # пустую страницу: «только распознанные» и «только требующие внимания» не
    # пересекаются. Когда корзина выбрана, показываем её содержимое
    # (объединение с обычными адресами работает как раньше — обе части уже
    # ограничены обработанными фото).
    bucket_requested = bool(
        addresses
        and any(
            str(value).strip().lower().endswith(f":{REVIEW_ADDRESS_ID}")
            or str(value).strip().lower().split(":", 1)[-1].startswith(
                UNRESOLVED_ADDRESS_ID
            )
            for value in addresses
        )
    )

    # Админ-фильтры «без номера»/«без кропа» ищут проблемы по всей выборке,
    # поэтому снимают «только распознанные»: иначе нераспознанные фото
    # (без адреса) в них вообще не попадали бы.
    if recognized_only and not bucket_requested and not (no_number or no_crop or no_description):
        # The grid shows a photo only after recognition has produced an
        # address: the LATEST HYBRID verdict has a final id, or a manual
        # override exists. A newer failed re-run hides the photo; an older
        # successful verdict does not keep it alive.
        # Videos live in a separate list and are not affected.
        clauses.append(_recognized_sql("t", address_expr=address_expr))

    if no_crop:
        # Synthetic-регион deep-scan создаётся по номеру без найденного щита:
        # настоящего billboard-кропа у такого фото нет.
        clauses.append(
            "NOT EXISTS ("
            "  SELECT 1 FROM public.photo_regions AS pr"
            "  WHERE pr.photo_id = t.photo_id AND pr.kind = 'billboard'"
            "    AND pr.detector IS DISTINCT FROM 'deep_scan_fullframe'"
            ")"
        )

    if no_number:
        clauses.append(
            "NOT EXISTS ("
            "  SELECT 1 FROM public.photo_plate AS pp"
            "  WHERE pp.photo_id = t.photo_id"
            ")"
        )

    if no_description:
        # QWEN-описание отсутствует: записи нет вовсе или description пустой.
        # Пробелы и переводы строк тоже считаются пустым описанием.
        clauses.append(
            "NOT EXISTS ("
            "  SELECT 1 FROM public.photo_qwen AS qd"
            "  WHERE qd.photo_id = t.photo_id"
            "    AND qd.description IS NOT NULL AND btrim(qd.description) <> ''"
            ")"
        )

    if not clauses:
        return "", params

    return " WHERE " + " AND ".join(clauses), params


def count_photos(
    *,
    query: str | None = None,
    addresses: list[str] | None = None,
    clients: list[str] | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    date_mode: str = "upload",
    collection_id: int | None = None,
    ids: list[str] | None = None,
    brand: str | None = None,
    tag: str | None = None,
    category: str | None = None,
    recognized_only: bool = False,
    combine: str = "union",
    group_addresses: list[str] | None = None,
    no_number: bool = False,
    no_crop: bool = False,
    no_description: bool = False,
) -> int:
    """Сколько фото подходит под те же фильтры, что и грид."""

    where, params = _photo_where(
        query=query,
        addresses=addresses,
        clients=clients,
        date_from=date_from,
        date_to=date_to,
        date_mode=date_mode,
        collection_id=collection_id,
        ids=ids,
        brand=brand,
        tag=tag,
        category=category,
        recognized_only=recognized_only,
        combine=combine,
        group_addresses=group_addresses,
        no_number=no_number,
        no_crop=no_crop,
        no_description=no_description,
    )
    sql = "SELECT count(*) FROM (" + _PHOTO_SELECT + where + ") AS filtered"

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return int(cur.fetchone()[0])


def list_photo_dates(
    *,
    query: str | None = None,
    addresses: list[str] | None = None,
    clients: list[str] | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    date_mode: str = "capture",
    collection_id: int | None = None,
    brand: str | None = None,
    tag: str | None = None,
    category: str | None = None,
    recognized_only: bool = True,
    combine: str = "union",
    group_addresses: list[str] | None = None,
    no_number: bool = False,
    no_crop: bool = False,
    no_description: bool = False,
) -> list[dict]:
    """
    Дни съёмки с числом фото — фасет для плиток мобильного «По датам».

    День — `COALESCE(taken_at, created_at)`: EXIF-дата съёмки, а при её
    отсутствии дата загрузки (таких фото в корпусе единицы). Условия отбора
    строит тот же `_photo_where`, что и грид: плитка и открывающаяся за ней
    сетка считают один и тот же набор, даже с фильтрами группы и адресов.

    `sample_photo_id` — стабильный представитель дня для превью плитки.
    """

    where, params = _photo_where(
        cursor=None,
        query=query,
        addresses=addresses,
        clients=clients,
        date_from=date_from,
        date_to=date_to,
        date_mode=date_mode,
        collection_id=collection_id,
        brand=brand,
        tag=tag,
        category=category,
        recognized_only=recognized_only,
        combine=combine,
        group_addresses=group_addresses,
        no_number=no_number,
        no_crop=no_crop,
        no_description=no_description,
    )
    sql = (
        "SELECT to_char(t.day, 'YYYY-MM-DD') AS day, count(*) AS photos, "
        "       min(t.photo_id) AS sample_photo_id "
        "FROM (SELECT COALESCE(taken_at, created_at)::date AS day, photo_id "
        "      FROM (" + _PHOTO_SELECT + where + ") AS s) AS t "
        "GROUP BY 1 ORDER BY 1 DESC"
    )

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return [
                {
                    "date": row[0],
                    "photos": int(row[1]),
                    "sample_photo_id": row[2],
                }
                for row in cur.fetchall()
            ]


def list_photos(
    *,
    limit: int,
    cursor: str | None = None,
    sort: str = "photo_id",
    order: str = "asc",
    query: str | None = None,
    addresses: list[str] | None = None,
    clients: list[str] | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    date_mode: str = "upload",
    collection_id: int | None = None,
    ids: list[str] | None = None,
    brand: str | None = None,
    tag: str | None = None,
    category: str | None = None,
    recognized_only: bool = False,
    combine: str = "union",
    group_addresses: list[str] | None = None,
    no_number: bool = False,
    no_crop: bool = False,
    no_description: bool = False,
) -> tuple[list[PhotoSummary], str | None]:
    """
    Return one page of registered photos ordered by photo_id.

    `addresses` are recognition results (HYBRID/DINO) and `clients` are the
    QWEN metadata; both accept several values with OR semantics (matching the
    legacy multi-select panels). `query` searches several fields at once
    (filename, client, brand, category, description, tags, address) and also
    resolves client/brand through the alias dictionary, so the canonical name
    finds the raw spellings QWEN produced. date_from/date_to filter by the upload date
    (photos.created_at) or, with date_mode="capture", by the EXIF capture
    date (photos.taken_at; photos without one are not matched). Fetches
    limit + 1 rows to detect a further page.

    `ids` switches the page to the caller's own order (a ranked search): the
    page is then taken by *rank offset*, and the cursor carries that offset as
    "rank:N". A photo_id cursor cannot continue a ranked list - it would both
    skip and repeat rows - so it is ignored in that mode.
    """

    if sort not in _SORT_EXPRESSIONS:
        raise ValueError(f"unsupported sort key: {sort}")

    if order not in {"asc", "desc"}:
        raise ValueError("order must be 'asc' or 'desc'")

    where, params = _photo_where(
        cursor=cursor,
        sort=sort,
        order=order,
        query=query,
        addresses=addresses,
        clients=clients,
        date_from=date_from,
        date_to=date_to,
        date_mode=date_mode,
        collection_id=collection_id,
        ids=ids,
        brand=brand,
        tag=tag,
        category=category,
        recognized_only=recognized_only,
        combine=combine,
        group_addresses=group_addresses,
        no_number=no_number,
        no_crop=no_crop,
        no_description=no_description,
    )
    sql = _PHOTO_SELECT + where

    order_param: list[str] | None = None
    offset = 0

    if ids:
        # Preserve the caller's order (e.g. a ranked search result) instead of
        # re-sorting by photo_id: the array position is the intended rank.
        order_param = list(ids)

        if cursor and cursor.startswith("rank:"):
            try:
                offset = max(0, int(cursor[len("rank:"):]))
            except ValueError:
                offset = 0

    if sort == "similarity" and cursor and cursor.startswith("sim:"):
        # Временная сортировка по сходству: курсор — смещение, потому что
        # само сходство вычисляется для выбранного адреса и не хранится в
        # строке. Ограничение по размеру не даёт испорченному курсору
        # запросить произвольно большую страницу.
        try:
            offset = max(0, min(int(cursor[len("sim:"):]), 1_000_000))
        except ValueError:
            offset = 0

    if order_param is not None:
        sql += (
            " ORDER BY array_position(%s::text[], t.photo_id) "
            "LIMIT %s OFFSET %s"
        )
        params.extend([order_param, limit + 1, offset])
    elif sort == "similarity":
        # Сортировка по сходству с выбранным слепком. Выражение зависит от
        # набора адресов, поэтому строится здесь, а не в статической карте
        # _SORT_EXPRESSIONS. Внешний SELECT нужен, чтобы ORDER BY мог
        # ссылаться на вычисленный столбец.
        address_ids, fingerprint_ids = _selected_similarity_scope(addresses)
        similarity_expr, similarity_params = _similarity_sql(
            "base",
            address_ids,
            fingerprint_ids,
        )
        direction = "DESC" if order == "desc" else "ASC"
        sql = (
            "SELECT base.*, "
            + similarity_expr
            + " AS similarity FROM ("
            + _PHOTO_SELECT
            + where
            + ") AS base ORDER BY similarity "
            + direction
            + " NULLS LAST, base.photo_id "
            + direction
            + " LIMIT %s OFFSET %s"
        )
        # The similarity expression is in the OUTER SELECT, so its placeholders
        # come before the inner WHERE placeholders in the SQL text. Keep the
        # parameter list in the same order: otherwise a date range shifts one
        # position and PostgreSQL tries to cast the similarity address array to
        # date (500: cannot cast type smallint[] to date).
        params = similarity_params + params
        params.extend([limit + 1, offset])
    elif sort == "photo_id":
        sql += " ORDER BY t.photo_id%s LIMIT %%s" % (
            " DESC" if order == "desc" else ""
        )
        params.append(limit + 1)
    else:
        # Порядок задаёт сервер: клиент больше не пересортировывает страницы.
        # Второй ключ (photo_id) делает порядок полным и устойчивым к
        # одинаковым значениям.
        direction = "DESC" if order == "desc" else "ASC"
        sql += (
            f" ORDER BY {sort_expression(sort)} {direction},"
            f" t.photo_id {direction} LIMIT %s"
        )
        params.append(limit + 1)

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()

    has_next = len(rows) > limit
    rows = rows[:limit]

    items = [_photo_row(row) for row in rows]

    # Превью фото, у которого оригинал исчез с диска, в гриде не показываем:
    # лечится перевесом путей или очисткой осиротевших превью. Проверка
    # постраничная (~100 stat-ов) и не читает содержимое файлов.
    for item, row in zip(items, rows):
        item.original_missing = original_missing_for_grid(
            row[12] if len(row) > 12 else None, ORIGINALS_ROOTS
        )

    if order_param is not None:
        # Rank-based cursor: the offset of the next page inside the ranked list.
        next_cursor = (
            f"rank:{offset + len(items)}" if has_next and items else None
        )
    elif sort == "similarity":
        next_cursor = (
            f"sim:{offset + len(items)}" if has_next and items else None
        )
    elif sort == "photo_id":
        next_cursor = items[-1].photo_id if has_next and items else None
    else:
        # Продолжение страницы — по значению ключа сортировки и photo_id.
        next_cursor = (
            encode_cursor(_sort_value(items[-1], sort), items[-1].photo_id)
            if has_next and items
            else None
        )

    return items, next_cursor


def _sort_value(item, sort: str):
    """Значение ключа сортировки у строки выдачи (для курсора страницы)."""

    if sort == "date":
        return item.taken_at or item.created_at

    if sort == "address":
        return item.simple_address or item.legal_address or item.address or ""

    return getattr(item, sort, "") or ""


def qwen_status_counts() -> dict:
    """photo_qwen row counts grouped by status."""

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT status, count(*) FROM public.photo_qwen GROUP BY status"
            )
            return {row[0]: int(row[1]) for row in cur.fetchall()}


def qwen_queue_counts() -> dict:
    """
    Состояние ОЧЕРЕДИ описаний (задания), а не статусов строк photo_qwen.

    Разница важна: остановленный или убитый воркер оставляет в `photo_qwen`
    строки в статусе RUNNING, хотя никакого задания больше нет. Окно раньше
    считало «в работе» именно по ним — после остановки описания оно
    показывало «2 в работе» и не давало поставить новый период (29.10.2026).
    """

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT status, count(*) FROM public.job_queue "
                "WHERE job_type = 'QWEN_PHOTO' GROUP BY status"
            )
            return {row[0]: int(row[1]) for row in cur.fetchall()}


def qwen_period_preview(*, date_from, date_to) -> dict:
    """Read-only counts for capture-date QWEN rescan preview."""

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(
                """
                SELECT count(*) AS photos,
                       count(q.photo_id) AS rows,
                       count(q.photo_id) FILTER (WHERE q.status = 'DONE') AS done,
                       count(q.photo_id) FILTER (WHERE q.status = 'FAILED') AS failed,
                       count(q.photo_id) FILTER (WHERE q.status = 'RUNNING') AS running,
                       count(q.photo_id) FILTER (WHERE q.status = 'PENDING') AS pending
                FROM public.photos AS p
                LEFT JOIN public.photo_qwen AS q ON q.photo_id = p.photo_id
                WHERE p.taken_at >= %s::date
                  AND p.taken_at < (%s::date + interval '1 day')
                """,
                (date_from, date_to),
            )
            photos, rows, done, failed, running, pending = map(int, cur.fetchone())
            cur.execute("SELECT count(*) FROM public.photo_qwen")
            all_active = int(cur.fetchone()[0])
            cur.execute("SELECT count(*) FROM public.photo_qwen_history")
            history = int(cur.fetchone()[0])
            cur.execute(
                "SELECT status, count(*) FROM public.job_queue "
                "WHERE job_type='QWEN_PHOTO' GROUP BY status"
            )
            queue = {row[0]: int(row[1]) for row in cur.fetchall()}
            # crop_index появляется только после migration 057; до её применения
            # preview обязан работать на текущей схеме и честно сообщать пробел.
            try:
                cur.execute(
                    """
                    SELECT count(DISTINCT p.photo_id),
                           count(DISTINCT p.photo_id) FILTER (WHERE r.photo_id IS NOT NULL),
                           count(*) FILTER (WHERE r.qwen_status='DONE'),
                           count(*) FILTER (WHERE r.qwen_status IS NULL OR r.qwen_status<>'DONE'),
                           count(DISTINCT p.photo_id) FILTER (WHERE r.crop_index > 0)
                    FROM public.photos p
                    LEFT JOIN public.photo_regions r
                      ON r.photo_id=p.photo_id AND r.kind='billboard'
                    WHERE p.taken_at >= %s::date
                      AND p.taken_at < (%s::date + interval '1 day')
                    """,
                    (date_from, date_to),
                )
                crops = cur.fetchone()
                multi_crop_schema = True
            except Exception:  # noqa: BLE001 - старая схема до migration 057
                conn.rollback()
                crops = (photos, 0, 0, 0, 0)
                multi_crop_schema = False

    return {
        "date_from": date_from,
        "date_to_inclusive": date_to,
        "photos_in_period": photos,
        "qwen_rows_in_period": rows,
        "done_in_period": done,
        "failed_in_period": failed,
        "running_in_period": running,
        "pending_in_period": pending,
        "active_qwen_rows_all_time": all_active,
        "history_rows_all_time": history,
        "qwen_queue": queue,
        "crop_coverage": {
            "multi_crop_schema": multi_crop_schema,
            "photos_in_scope": int(crops[0]),
            "photos_with_billboard_regions": int(crops[1]),
            "crop_rows": int(crops[2]),
            "crop_rows_missing_qwen": int(crops[3]),
            "photos_with_secondary_crops": int(crops[4]),
        },
    }


def qwen_stats() -> dict:
    """
    One snapshot for the QWEN card: base size, statuses and last runs.

    `photo_qwen` only has a row per described photo, so its status counts are
    *not* the base size: a photo that was never queued has no row at all. The
    card needs both numbers, hence `photos` (registered photos) next to
    `counts`.

    `processed` counts photos that HAVE a description, not rows currently in
    status DONE: a re-run flips the row to RUNNING while the previous
    description stays in place (`mark_running` does not clear it), so counting
    DONE made the counter go backwards during a re-recognition pass.

    `successful` / `done_empty` split DONE rows by whether the model actually
    produced a description: a false-positive billboard crop still finishes the
    job DONE while the answer comes back empty. The two counters do not
    overlap and sum up to `counts["DONE"]`, so the card renders them as
    non-overlapping rows next to FAILED.

    `runs` groups finished QWEN jobs by the trigger recorded in the payload
    ("manual" / "automation" / "pipeline"; older rows default to "manual"),
    so the window can show when each kind last ran.
    """

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM public.photos")
            photos = int(cur.fetchone()[0])

            cur.execute(
                "SELECT status, count(*) FROM public.photo_qwen GROUP BY status"
            )
            counts = {row[0]: int(row[1]) for row in cur.fetchall()}

            cur.execute(
                "SELECT count(*) FROM public.photo_qwen "
                "WHERE description IS NOT NULL AND btrim(description) <> ''"
            )
            described = int(cur.fetchone()[0])

            # DONE разбивается по факту описания: задание завершилось, но
            # модель вернула пустой JSON (ложный кроп щита) — строка DONE с
            # пустым описанием. Счётчики не пересекаются и в сумме дают DONE.
            cur.execute(
                "SELECT count(*) FILTER ("
                "      WHERE status = 'DONE' "
                "        AND description IS NOT NULL AND btrim(description) <> ''"
                "    ) AS successful, "
                "    count(*) FILTER ("
                "      WHERE status = 'DONE' "
                "        AND (description IS NULL OR btrim(description) = '')"
                "    ) AS done_empty "
                "FROM public.photo_qwen"
            )
            successful, done_empty = (int(v) for v in cur.fetchone())

            # Какая модель дала описания: при смене модели видно, что
            # перераспознано, а что ещё держит старый результат.
            cur.execute(
                "SELECT qwen_model, count(*) FROM public.photo_qwen "
                "WHERE qwen_model IS NOT NULL AND qwen_model <> '' "
                "GROUP BY 1 ORDER BY 2 DESC, 1"
            )
            models = [
                {"model": row[0], "photos": int(row[1])}
                for row in cur.fetchall()
            ]

            # Расход облака: локальная Ollama токенов не сообщает.
            cur.execute(
                "SELECT COALESCE(SUM(prompt_tokens), 0), "
                "       COALESCE(SUM(completion_tokens), 0), "
                "       COALESCE(SUM(total_tokens), 0) "
                "FROM public.photo_qwen"
            )
            tokens_row = cur.fetchone()
            tokens = {
                "prompt": int(tokens_row[0]),
                "completion": int(tokens_row[1]),
                "total": int(tokens_row[2]),
            }

            cur.execute("SELECT count(*) FROM public.photo_qwen_history")
            history_rows = int(cur.fetchone()[0])

            # Очередь распознавания: сколько заданий ждёт и сколько выполняется.
            # `counts` выше — это строки описаний, а не очередь: фото без
            # строки в photo_qwen там не видно, поэтому шапке нужен счётчик
            # именно заданий.
            cur.execute(
                """
                SELECT count(*) FILTER (WHERE status = 'PENDING'),
                       count(*) FILTER (WHERE status = 'RUNNING'),
                       count(*) FILTER (WHERE status = 'PAUSED')
                FROM public.job_queue
                WHERE job_type = 'QWEN_PHOTO'
                """
            )
            jobs_row = cur.fetchone()
            jobs = {
                "pending": int(jobs_row[0]),
                "running": int(jobs_row[1]),
                "paused": int(jobs_row[2]),
            }

            # Текущая выборка распознавания: «обработано / всего» для того,
            # что идёт сейчас. Активных запусков может быть несколько
            # (например, ручной запуск 20 фото поверх массового бэклога),
            # поэтому суммируем ВСЕ активные: показывать только свежий —
            # значит маскировать ход большого прогона парой 0/20.
            # Числа берём живыми из связей задания↔запуск, а не из
            # сохранённых счётчиков: они отстают, пока очередь ещё идёт.
            # Если активных нет — показываем последний завершённый.
            cur.execute(
                """
                SELECT rh.run_id, rh.title, rh.status,
                       count(q.id) AS total,
                       count(*) FILTER (WHERE q.status = 'DONE') AS done,
                       count(*) FILTER (WHERE q.status = 'FAILED') AS failed
                FROM public.run_history AS rh
                LEFT JOIN public.run_history_jobs AS j ON j.run_id = rh.run_id
                LEFT JOIN public.job_queue AS q ON q.id = j.job_id
                WHERE rh.kind = 'qwen'
                  AND rh.status IN ('RUNNING', 'PENDING')
                GROUP BY rh.run_id, rh.title, rh.status
                ORDER BY count(q.id) DESC, rh.run_id DESC
                """
            )
            active_rows = cur.fetchall()
            batch = None

            if active_rows:
                batch_run_id, batch_title, batch_status = active_rows[0][:3]
                batch = {
                    "run_id": int(batch_run_id),
                    # Заголовок берём у самого большого запуска; если их
                    # несколько — показываем, что это объединение партий.
                    "title": (
                        batch_title
                        if len(active_rows) == 1
                        else f"{batch_title} (+{len(active_rows) - 1} паралл.)"
                    ),
                    "status": batch_status,
                    "total": sum(int(row[3]) for row in active_rows),
                    "done": sum(int(row[4]) for row in active_rows),
                    "failed": sum(int(row[5]) for row in active_rows),
                }
            else:
                cur.execute(
                    """
                    SELECT run_id, title, status
                    FROM public.run_history
                    WHERE kind = 'qwen'
                    ORDER BY run_id DESC
                    LIMIT 1
                    """
                )
                batch_row = cur.fetchone()
                if batch_row is not None:
                    batch_run_id, batch_title, batch_status = batch_row
                    cur.execute(
                        """
                        SELECT count(*) AS total,
                               count(*) FILTER (WHERE q.status = 'DONE') AS done,
                               count(*) FILTER (WHERE q.status = 'FAILED') AS failed
                        FROM public.run_history_jobs AS j
                        JOIN public.job_queue AS q ON q.id = j.job_id
                        WHERE j.run_id = %s
                        """,
                        (int(batch_run_id),),
                    )
                    total_row = cur.fetchone()
                    batch = {
                        "run_id": int(batch_run_id),
                        "title": batch_title,
                        "status": batch_status,
                        "total": int(total_row[0]),
                        "done": int(total_row[1]),
                        "failed": int(total_row[2]),
                    }

            # «Уточнение» — хвост этапа описаний: идёт своей очередью, но
            # показывается в шапке рядом с ним. Счётчик берём из прогресса
            # задания (его пишет воркер), пока этап не завершён.
            cur.execute(
                """
                SELECT id, status, progress
                FROM public.job_queue
                WHERE job_type = 'REFINE'
                  AND status IN ('PENDING', 'RUNNING', 'PAUSED')
                ORDER BY id DESC
                LIMIT 1
                """
            )
            refine_row = cur.fetchone()
            refine = None

            if refine_row is not None:
                refine_progress = refine_row[2] or {}
                refine = {
                    "job_id": int(refine_row[0]),
                    "status": refine_row[1],
                    "done": int(refine_progress.get("done") or 0),
                    "total": int(refine_progress.get("total") or 0),
                }

            cur.execute(
                """
                SELECT COALESCE(payload ->> 'source', 'manual') AS source,
                       count(*) AS jobs,
                       max(finished_at) AS last_finished_at,
                       count(*) FILTER (WHERE status = 'FAILED') AS failed
                FROM public.job_queue
                WHERE job_type = 'QWEN_PHOTO'
                GROUP BY 1
                ORDER BY 1
                """
            )
            runs = [
                {
                    "source": row[0],
                    "jobs": int(row[1]),
                    "last_finished_at": row[2],
                    "failed": int(row[3]),
                }
                for row in cur.fetchall()
            ]

    return {
        "photos": photos,
        "counts": counts,
        "processed": described,
        "successful": successful,
        "done_empty": done_empty,
        "remaining": max(0, photos - described),
        "queued": counts.get("PENDING", 0) + counts.get("RUNNING", 0),
        "jobs": jobs,
        "batch": batch,
        # Активное «Уточнение» (или None): этап идёт своей очередью, поэтому
        # в шапке показывается отдельным счётчиком.
        "refine": refine,
        "models": models,
        "tokens": tokens,
        "history_rows": history_rows,
        "runs": runs,
    }


def photo_ids_with_qwen_status(status: str) -> list[str]:
    """photo_ids whose QWEN row has the given status (ordered)."""

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT photo_id FROM public.photo_qwen "
                "WHERE status = %s ORDER BY photo_id",
                (status,),
            )
            return [row[0] for row in cur.fetchall()]


def get_photo(photo_id: str) -> PhotoSummary | None:
    """Return one registered photo, or None when it does not exist."""

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                _PHOTO_SELECT + " WHERE t.photo_id = %s",
                (photo_id,),
            )
            row = cur.fetchone()

    return _photo_row(row) if row is not None else None


def all_photo_ids() -> list[str]:
    """Return every registered photo_id, ordered."""

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT photo_id FROM public.photos ORDER BY photo_id")
            return [row[0] for row in cur.fetchall()]


def photo_ids_without_description() -> list[str]:
    """photo_ids с отсутствующим или пустым описанием (дописать остаток).

    Противоположность полному прогону: фото с готовым описанием не
    ставятся в очередь вовсе, поэтому уже существующие результаты
    не перезаписываются (владелец, 19.11.2026).
    """

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT p.photo_id
                FROM public.photos AS p
                LEFT JOIN public.photo_qwen AS q
                       ON q.photo_id = p.photo_id
                      AND q.description IS NOT NULL
                      AND btrim(q.description) <> ''
                WHERE q.photo_id IS NULL
                ORDER BY p.photo_id
                """
            )
            return [row[0] for row in cur.fetchall()]


def review_count(
    low_score: float | None = None,
    min_margin: float | None = None,
) -> int:
    """
    Сколько фото попадёт в «Требуют проверки» при заданном пороге.

    Ничего не меняет: используется предпросмотром в настройках, чтобы подобрать
    значение по своему корпусу, не сохраняя его вслепую.
    """

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT count(*) FROM public.photos AS p "
                f"WHERE NOT {_recognized_sql('p', low_score, min_margin)} "
                f"AND {_has_done_verdict_sql('p')} "
                f"AND {_PREVIEW_READY_SQL}"
            )
            row = cur.fetchone()

    return int(row[0]) if row else 0


def list_addresses(
    *,
    limit: int | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    date_mode: str = "upload",
    clients: list[str] | None = None,
    group: str | None = None,
    include_unresolved: bool = False,
) -> list[dict]:
    """
    The address filter of the photo page: one entry per legal address.

    The list is built from ``address_directory``, not from fingerprints: one
    row per legal address, shown under its short (simple) name. Several active
    fingerprints may belong to one address; their photos are summed. An
    address without an active fingerprint stays in the panel with count 0
    until a fingerprint is linked and photos are recognised. Archived
    fingerprints take part in neither recognition nor the panel.

    ``address`` is the value the filter sends (``addr:<address_id>``); legacy
    fingerprint ids are still accepted for old collections and saved searches.
    ``fingerprints`` lists the active ids behind the address.

    ``group`` — закладка кнопки верхней панели: фильтр идёт в SQL, до всякого
    ограничения длины. Раньше он применялся в Python уже после `LIMIT`, и
    список по кнопке обрезался по алфавиту (у «Экранов» терялось 34 адреса из
    95). ``limit=None`` — весь список: адресов в справочнике больше тысячи, и
    молчаливое усечение здесь показывало бы не то, что есть.

    ``include_unresolved`` (только Администратор, тестовый режим) добавляет
    служебную строку «Нераспознанные»: фото с низкой уверенностью, где номер
    таблички не помог. Причина у каждого фото одна из
    ``UNRESOLVED_REASONS``.
    """

    if date_mode not in {"upload", "capture"}:
        raise ValueError("date_mode must be 'upload' or 'capture'")

    # Два запроса ниже используют разные алиасы: список адресов — `eff AS e`,
    # счётчик «Требуют проверки» — CTE `t`. Один общий период с `e.` в обоих
    # давал UndefinedTable во втором запросе.
    date_column = "e.taken_at" if date_mode == "capture" else "e.created_at"
    date_column_t = "t.taken_at" if date_mode == "capture" else "t.created_at"
    period_parts: list[str] = []
    period_parts_t: list[str] = []
    period_params: list[object] = []

    if date_from:
        period_parts.append(f"{date_column} >= %s::date")
        period_parts_t.append(f"{date_column_t} >= %s::date")
        period_params.append(date_from)

    if date_to:
        period_parts.append(f"{date_column} < (%s::date + interval '1 day')")
        period_parts_t.append(
            f"{date_column_t} < (%s::date + interval '1 day')"
        )
        period_params.append(date_to)

    period_sql = " AND ".join(period_parts) or "TRUE"
    period_sql_t = " AND ".join(period_parts_t) or "TRUE"

    # В режиме приоритета по клиентам адреса сужаются до тех, где эти
    # клиенты есть; счётчики считаются по тому же условию.
    client_sql = ""
    client_params: list[object] = []

    if clients:
        client_where, client_params = _photo_where(clients=clients)
        client_sql = client_where.removeprefix(" WHERE ")

    # Клиентский отбор написан для алиаса `t` (общий с гридом), а источник
    # счётчиков называется `t` в одном запросе и `s` в другом.
    client_filter_t = f"AND ({client_sql})" if client_sql else ""
    client_filter_s = (
        f"AND ({client_sql.replace('t.', 's.')})" if client_sql else ""
    )
    # Источник одинаков для обоих запросов: адресный слепок и две даты.
    # Клиент QWEN добавляется только когда он действительно отбирается.
    source_sql = _verdict_source_sql(with_qwen=bool(clients))

    with get_connection() as conn:
        with conn.cursor() as cur:
            # Фото считаются по юридическому адресу из справочника: у адреса
            # может быть несколько активных слепков, а адрес без слепков
            # остаётся в списке с нулём. Архивные слепки не участвуют.
            cur.execute(
                """
                WITH src AS (""" + source_sql + """),
                amap AS MATERIALIZED (""" + _ADDRESS_MAP_SQL + """),
                eff AS (
                    SELECT s.photo_id, s.created_at, s.taken_at,
                           COALESCE(ov.address_id, m.address_id) AS address_id
                    FROM src AS s
                    LEFT JOIN public.photo_address_overrides AS ov
                           ON ov.photo_id = s.photo_id
                    LEFT JOIN amap AS m ON m.fingerprint_id = s.addr_fp
                    WHERE (s.addr_fp IS NOT NULL OR ov.address_id IS NOT NULL)
                    """ + client_filter_s + """
                )
                SELECT d.address_id, d.simple_address, d.legal_address,
                       d.format, d.city, d.scope,
                       count(e.photo_id) AS count,
                       count(e.photo_id) FILTER (WHERE """ + period_sql + """) AS period_count
                FROM public.address_directory AS d
                LEFT JOIN eff AS e ON e.address_id = d.address_id
                WHERE d.active
                  """ + ("AND d.panel_group = %s " if group else "") + """
                GROUP BY d.address_id, d.simple_address, d.legal_address,
                         d.format, d.city
                """ + ("HAVING count(e.photo_id) > 0 " if clients else "") + """
                ORDER BY lower(COALESCE(NULLIF(btrim(d.simple_address), ''),
                                        d.legal_address)),
                         d.address_id
                """ + ("LIMIT %s" if limit else "") + """
                """,
                # Порядок плейсхолдеров — по тексту запроса: сначала отбор по
                # клиентам в CTE `eff`, затем период в списке выборки, потом
                # закладка в WHERE и только потом ограничение длины.
                client_params
                + period_params
                + ([group] if group else [])
                + ([limit] if limit else []),
            )
            rows = cur.fetchall()

            # «Требуют проверки»: фото, которые не разошлись по адресам. Считаются тем
            # же условием распознавания и тем же периодом, что и адреса выше.
            cur.execute(
                """
                WITH src AS (""" + source_sql + """)
                SELECT count(*) AS total,
                       count(*) FILTER (WHERE """ + period_sql_t + """) AS period_total
                FROM src AS t
                LEFT JOIN public.photo_address_overrides AS ov
                       ON ov.photo_id = t.photo_id
                WHERE NOT (t.addr_fp IS NOT NULL OR ov.address_id IS NOT NULL)
                  AND t.has_verdict
                  """ + client_filter_t + """
                """,
                period_params + client_params,
            )
            review_total, review_period = cur.fetchone()

            unresolved_counts: dict[str, int] = {}
            unresolved_period: dict[str, int] = {}

            if include_unresolved:
                low = unresolved_low_confidence()
                very_low = unresolved_very_low_confidence()

                cur.execute(
                    """
                    WITH src AS (""" + source_sql + """),
                    amap AS MATERIALIZED (""" + _ADDRESS_MAP_SQL + """),
                    eff AS (
                        SELECT s.photo_id, s.created_at, s.taken_at,
                               COALESCE(ov.address_id, m.address_id) AS address_id,
                               ov.address_id AS override_id,
                               s.confidence, s.plate_number,
                               regexp_replace(ph.source_path, '/[^/]+$', '') AS folder
                        FROM src AS s
                        JOIN public.photos AS ph ON ph.photo_id = s.photo_id
                        LEFT JOIN public.photo_address_overrides AS ov
                               ON ov.photo_id = s.photo_id
                        LEFT JOIN amap AS m ON m.fingerprint_id = s.addr_fp
                        WHERE s.has_verdict
                          """ + client_filter_s + """
                    ),
                    plate_pool AS (
                        SELECT number
                        FROM public.address_directory
                        WHERE active = TRUE
                          AND number IS NOT NULL
                          AND btrim(number) <> ''
                    ),
                    -- Кадры без таблички: их отбираем по серии и уверенности.
                    candidates AS (
                        SELECT * FROM eff
                        WHERE COALESCE(confidence, 0) < %s
                          AND plate_number IS NULL
                          AND override_id IS NULL
                          -- Без billboard-региона читать нечего: это мусор,
                          -- а не нераспознанная табличка.
                          AND EXISTS (
                              SELECT 1 FROM public.photo_regions AS pr
                              WHERE pr.photo_id = eff.photo_id
                                AND pr.kind = 'billboard'
                          )
                    ),
                    folders AS (SELECT DISTINCT folder FROM candidates),
                    -- Соседи считаются по всем фото папок-кандидатов, иначе
                    -- голоса были бы только у самих сомнительных кадров.
                    in_folders AS (
                        SELECT * FROM eff
                        WHERE folder IN (SELECT folder FROM folders)
                          AND taken_at IS NOT NULL
                          AND folder <> ''
                    ),
                    marked AS (
                        SELECT x.*,
                               sum(x.boundary) OVER (
                                   PARTITION BY x.folder
                                   ORDER BY x.taken_at, x.photo_id
                               ) AS burst
                        FROM (
                            SELECT *,
                                   CASE WHEN lag(taken_at) OVER w IS NULL
                                          OR taken_at - lag(taken_at) OVER w
                                             > interval '10 seconds'
                                        THEN 1 ELSE 0 END AS boundary
                            FROM in_folders
                            WINDOW w AS (
                                PARTITION BY folder ORDER BY taken_at, photo_id
                            )
                        ) AS x
                    ),
                    votes AS (
                        SELECT burst, address_id, count(*) AS n
                        FROM marked
                        WHERE address_id IS NOT NULL
                        GROUP BY 1, 2
                    ),
                    burst_top AS (
                        SELECT DISTINCT ON (burst)
                               burst, address_id AS winner, n,
                               sum(n) OVER (PARTITION BY burst) AS total
                        FROM votes
                        ORDER BY burst, n DESC, address_id
                    ),
                    -- Оставляем: без адреса, очень низкую уверенность или
                    -- разногласие с серией (минимум 3 голоса, доля 0.75).
                    scored AS (
                        SELECT c.photo_id, c.created_at, c.taken_at,
                               c.address_id, c.confidence,
                               (t.winner IS NOT NULL
                                AND t.winner = c.address_id
                                AND t.total >= 3
                                AND t.n::float / t.total >= 0.75) AS series_confirmed,
                               (t.winner IS NOT NULL
                                AND t.winner IS DISTINCT FROM c.address_id
                                AND t.total >= 3
                                AND t.n::float / t.total >= 0.75) AS series_disagrees
                        FROM candidates AS c
                        JOIN marked AS m ON m.photo_id = c.photo_id
                        LEFT JOIN burst_top AS t ON t.burst = m.burst
                    ),
                    -- Оставляем: без адреса, разногласие с серией или очень
                    -- низкую уверенность, которую серия НЕ подтверждает.
                    -- Подтверждённый соседями адрес считается распознанным,
                    -- даже если табличка не читается.
                    kept_no_number AS (
                        SELECT photo_id, created_at, taken_at
                        FROM scored
                        WHERE address_id IS NULL
                           OR series_disagrees
                           OR (COALESCE(confidence, 0) < %s
                               AND NOT series_confirmed)
                    ),
                    plate_reasons AS (
                        SELECT e.created_at, e.taken_at,
                               CASE
                                   WHEN e.address_id IS NULL
                                        AND NOT EXISTS (
                                            SELECT 1 FROM plate_pool AS pp
                                            WHERE pp.number = e.plate_number
                                        ) THEN 'number_not_in_pool'
                                   WHEN e.address_id IS NULL THEN 'number_unmapped'
                                   WHEN EXISTS (
                                       SELECT 1 FROM public.address_directory AS d
                                       WHERE d.address_id = e.address_id
                                         AND btrim(COALESCE(d.number, ''))
                                             = e.plate_number
                                   ) THEN NULL
                                   WHEN EXISTS (
                                       SELECT 1 FROM plate_pool AS pp
                                       WHERE pp.number = e.plate_number
                                   ) THEN 'number_mismatch'
                                   -- Адрес распознан, номер не читается или его
                                   -- нет в пуле: фото распознано.
                                   ELSE NULL
                               END AS reason
                        FROM eff AS e
                        WHERE COALESCE(e.confidence, 0) < %s
                          AND e.plate_number IS NOT NULL
                    ),
                    reasons AS (
                        SELECT 'no_number'::text AS reason, created_at, taken_at
                        FROM kept_no_number
                        UNION ALL
                        SELECT reason, created_at, taken_at
                        FROM plate_reasons
                        WHERE reason IS NOT NULL
                    )
                    SELECT e.reason,
                           count(*) AS total,
                           count(*) FILTER (WHERE """ + period_sql + """) AS period_total
                    FROM reasons AS e
                    GROUP BY 1
                    """,
                    # Порядок плейсхолдеров по тексту: клиенты → порог
                    # кандидатов → очень низкая уверенность → порог номерных
                    # причин → период.
                    client_params
                    + [low, very_low, low]
                    + period_params,
                )
                for reason, total, period_total in cur.fetchall():
                    unresolved_counts[str(reason)] = int(total)
                    unresolved_period[str(reason)] = int(period_total)

            cur.execute(
                """
                SELECT af.address_id, af.fingerprint_id
                FROM public.address_fingerprints AS af
                JOIN public.fingerprints AS reg
                  ON reg.fingerprint_id = af.fingerprint_id
                 AND reg.active
                WHERE af.active
                ORDER BY af.address_id, af.fingerprint_id
                """
            )
            mapped: dict[int, list[str]] = {}
            for address_id, fingerprint_id in cur.fetchall():
                mapped.setdefault(int(address_id), []).append(fingerprint_id)

    items: list[dict] = []

    if int(review_total or 0) > 0:
        items.append(
            {
                "address": REVIEW_ADDRESS_VALUE,
                "address_id": None,
                "name": REVIEW_NAME,
                "simple_address": REVIEW_NAME,
                "legal_address": "",
                "fingerprints": [],
                "count": int(review_total),
                "period_count": int(review_period or 0),
                "review": True,
            }
        )

    unresolved_total = sum(unresolved_counts.values())
    if include_unresolved and unresolved_total > 0:
        items.append(
            {
                "address": UNRESOLVED_ADDRESS_VALUE,
                "address_id": None,
                "name": UNRESOLVED_NAME,
                "simple_address": UNRESOLVED_NAME,
                "legal_address": "",
                "fingerprints": [],
                "count": unresolved_total,
                "period_count": sum(unresolved_period.values()),
                "review": False,
                "unresolved": True,
            }
        )

        # Подкорзины по причинам попадания: каждая кликабельна и фильтрует
        # галерею своим значением `addr:unresolved:<причина>`.
        for reason in UNRESOLVED_REASONS:
            count = unresolved_counts.get(reason, 0)
            if count <= 0:
                continue
            label = UNRESOLVED_REASONS[reason]
            items.append(
                {
                    "address": f"{UNRESOLVED_ADDRESS_VALUE}:{reason}",
                    "address_id": None,
                    "name": label,
                    "simple_address": label,
                    "legal_address": "",
                    "fingerprints": [],
                    "count": count,
                    "period_count": unresolved_period.get(reason, 0),
                    "review": False,
                    "unresolved": True,
                    "unresolved_reason": reason,
                    "parent": UNRESOLVED_ADDRESS_VALUE,
                }
            )

    for (
        address_id,
        simple_address,
        legal_address,
        format_name,
        city,
        scope,
        count,
        period_count,
    ) in rows:
        address_id = int(address_id)
        name = (simple_address or legal_address or f"Адрес {address_id}").strip()

        items.append(
            {
                "address": f"addr:{address_id}",
                "address_id": address_id,
                "name": name,
                "simple_address": simple_address,
                "legal_address": legal_address,
                "format": format_name or "",
                "city": city or "",
                "scope": scope or "",
                "fingerprints": mapped.get(address_id, []),
                "count": int(count),
                "period_count": int(period_count),
                "review": False,
            }
        )

    return items


def stats(
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    date_mode: str = "upload",
) -> dict:
    """
    Counts for the status bar at the bottom of the window.

    `photos`/`videos` and `last_*` are all-time. `period_photos`/`period_videos`
    repeat the counts with the caller's date range. `addresses` counts the
    addresses that actually received a HYBRID verdict (or a manual override),
    not every row of the address directory.
    """

    if date_mode not in {"upload", "capture"}:
        raise ValueError("date_mode must be 'upload' or 'capture'")

    date_column = "created_at" if date_mode == "upload" else "taken_at"
    period_parts: list[str] = []
    period_params: list[object] = []

    if date_from:
        period_parts.append(f"{date_column} >= %s::date")
        period_params.append(date_from)

    if date_to:
        period_parts.append(f"{date_column} < (%s::date + interval '1 day')")
        period_params.append(date_to)

    period_sql = " AND ".join(period_parts) or "TRUE"

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    (SELECT count(*) FROM public.photos),
                    (SELECT count(*) FROM public.photos WHERE """ + period_sql + """),
                    (SELECT count(DISTINCT LOWER(COALESCE(a.canonical, q.client)))
                       FROM public.photo_qwen AS q
                       LEFT JOIN public.client_aliases AS a
                              ON LOWER(a.alias) = LOWER(q.client)
                             AND a.kind = 'client'
                      WHERE q.client IS NOT NULL AND q.client <> ''
                        AND """ + _recognized_sql("q") + """),
                    (SELECT max(created_at) FROM public.photos)
                """,
                period_params,
            )
            row = cur.fetchone()

            # Recognised addresses: a HYBRID final id or a manual override,
            # folded to the legal address exactly like the panel.
            #
            # Запрос намеренно НЕ использует _PHOTO_SELECT: для счётчика нужен
            # только адрес, а полная выборка считает ещё пять коррелированных
            # подзапросов на каждое фото (подсказка, уверенность, отрыв,
            # второй адрес). На 57 тысячах фото это выливалось в минуту работы
            # и держало соединение пула — интерфейс висел на загрузке.
            #
            # Адресный слепок берётся одним LATERAL-соединением: иначе сходство,
            # отрыв и адрес считались тремя подзапросами по одной и той же
            # цепочке (замер — в докстринге _latest_verdict_lateral_sql).
            cur.execute(
                """
                WITH src AS (""" + _verdict_source_sql() + """),
                amap AS MATERIALIZED (""" + _ADDRESS_MAP_SQL + """),
                mapped AS (
                    SELECT COALESCE(ov.address_id, m.address_id) AS address_id
                    FROM src AS s
                    LEFT JOIN public.photo_address_overrides AS ov
                           ON ov.photo_id = s.photo_id
                    LEFT JOIN amap AS m ON m.fingerprint_id = s.addr_fp
                    WHERE s.addr_fp IS NOT NULL OR ov.address_id IS NOT NULL
                )
                SELECT count(DISTINCT m.address_id)
                FROM mapped AS m
                JOIN public.address_directory AS d
                  ON d.address_id = m.address_id
                 AND d.active
                WHERE m.address_id IS NOT NULL
                """
            )
            addresses = int(cur.fetchone()[0])

            cur.execute("SELECT to_regclass('public.video_assets')")
            has_video_table = cur.fetchone()[0] is not None

            if has_video_table:
                # Video assets carry taken_at as well (ingest fills it); use
                # the same date mode as the video list and the photo grid.
                video_date_column = (
                    "taken_at" if date_mode == "capture" else "created_at"
                )
                video_parts: list[str] = []
                video_params: list[object] = []

                if date_from:
                    video_parts.append(
                        f"{video_date_column} >= %s::date"
                    )
                    video_params.append(date_from)

                if date_to:
                    video_parts.append(
                        f"{video_date_column} < (%s::date + interval '1 day')"
                    )
                    video_params.append(date_to)

                video_period_sql = " AND ".join(video_parts) or "TRUE"
                cur.execute(
                    "SELECT count(*), max(created_at), "
                    "count(*) FILTER (WHERE " + video_period_sql + ") "
                    "FROM public.video_assets",
                    video_params,
                )
                video_count, last_video_at, period_videos = cur.fetchone()
            else:
                video_count, last_video_at, period_videos = 0, None, 0

    return {
        "photos": int(row[0]),
        "videos": int(video_count),
        "period_photos": int(row[1]),
        "period_videos": int(period_videos),
        "addresses": addresses,
        "clients": int(row[2]),
        "last_photo_at": row[3],
        "last_video_at": last_video_at,
    }


def get_photo_address_override(photo_id: str) -> dict | None:
    """Legal-address override + provenance for one photo (None when not set)."""

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT o.address_id, d.legal_address, d.simple_address,
                       o.updated_at, o.source, o.plate_number
                FROM public.photo_address_overrides AS o
                JOIN public.address_directory AS d
                  ON d.address_id = o.address_id
                 AND d.active
                WHERE o.photo_id = %s
                """,
                (photo_id,),
            )
            row = cur.fetchone()

    if row is None:
        return None

    return {
        "address_id": int(row[0]),
        "legal_address": row[1],
        "simple_address": row[2],
        "updated_at": row[3],
        "source": row[4],
        "plate_number": row[5],
    }


def _fingerprint_label_sql(ref: str) -> str:
    """Адрес слепка одной строкой «№ N · Простой адрес» (или сам слепок)."""

    return (
        "COALESCE("
        "  (SELECT max(d.number || ' · ' || coalesce(nullif(d.simple_address, ''), d.legal_address))"
        f"   FROM public.address_fingerprints AS afx"
        f"   JOIN public.address_directory AS d ON d.address_id = afx.address_id"
        f"   WHERE afx.fingerprint_id = {ref} AND afx.active),"
        f"  {ref})"
    )


def photo_trace(photo_id: str) -> dict | None:
    """
    Полная цепочка распознавания одного фото для вкладки «Арбитраж».

    Одним запросом: само фото (путь оригинала), прочитанный номер таблички,
    последний вердикт DINO, последний вердикт HYBRID и итоговый адрес так,
    как его показывает грид: ручная/номерная правка (override) важнее
    вердикта HYBRID (арбитраж пишет финальный слепок обратно в
    ``hybrid_results.hybrid_final_id``), тот — важнее DINO.
    """

    label_dino = _fingerprint_label_sql("dr.dino_best_id")
    label_hybrid_orig = _fingerprint_label_sql("hr.hybrid_original_id")
    label_hybrid_final = _fingerprint_label_sql("hr.hybrid_final_id")

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT
                    p.photo_id, p.filename, p.source_path, p.taken_at,
                    p.size_bytes, p.width, p.height,
                    pr.plate_number, pr.plate_suffix, pr.plate_status,
                    pp.plate_number, pp.plate_confidence,
                    dr.run_id, dr.batch_id, dr.status, dr.dino_best_id,
                    {label_dino} AS dino_best_label,
                    dr.dino_score, dr.dino_second_score, dr.dino_margin,
                    dr.dino_confidence, dr.finished_at, dr.error_message,
                    hr.hybrid_run_id, hr.status, hr.hybrid_original_id,
                    {label_hybrid_orig} AS hybrid_original_label,
                    hr.hybrid_final_id,
                    {label_hybrid_final} AS hybrid_final_label,
                    hr.hybrid_changed, hr.hybrid_old_score, hr.hybrid_score,
                    hr.hybrid_margin, hr.hybrid_neighbors, hr.finished_at,
                    hr.error_message,
                    o.address_id, o.legal_address, o.simple_address,
                    o.source, o.plate_number, o.updated_at
                FROM public.photos AS p
                LEFT JOIN public.photo_plate AS pp
                       ON pp.photo_id = p.photo_id
                LEFT JOIN LATERAL (
                    SELECT r.plate_number, r.plate_suffix, r.plate_status
                    FROM public.photo_regions AS r
                    WHERE r.photo_id = p.photo_id AND r.kind = 'billboard'
                      AND r.plate_number IS NOT NULL
                    ORDER BY
                        -- Сначала номер пайплайна (photo_plate, DONE), затем
                        -- любой DONE-регион, затем последний сохранённый
                        -- (REVIEW-фолбэк): карточка и пайплайн показывают один
                        -- номер, когда DONE есть.
                        (pp.plate_number IS NOT NULL
                         AND r.plate_status = 'DONE'
                         AND r.plate_number = pp.plate_number) DESC,
                        (r.plate_status = 'DONE') DESC,
                        r.plate_finished_at DESC NULLS LAST,
                        r.region_id DESC
                    LIMIT 1
                ) AS pr ON TRUE
                LEFT JOIN LATERAL (
                    SELECT r.*
                    FROM public.dino_runs AS r
                    WHERE r.photo_id = p.photo_id
                    ORDER BY (r.status = 'DONE') DESC,
                             r.finished_at DESC NULLS LAST, r.run_id DESC
                    LIMIT 1
                ) AS dr ON TRUE
                LEFT JOIN LATERAL (
                    SELECT h.*
                    FROM public.hybrid_results AS h
                    WHERE h.photo_id = p.photo_id AND h.status = 'DONE'
                    ORDER BY h.finished_at DESC NULLS LAST,
                             h.hybrid_run_id DESC
                    LIMIT 1
                ) AS hr ON TRUE
                LEFT JOIN LATERAL (
                    SELECT o.address_id, d.legal_address, d.simple_address,
                           o.source, o.plate_number, o.updated_at
                    FROM public.photo_address_overrides AS o
                    JOIN public.address_directory AS d
                      ON d.address_id = o.address_id AND d.active
                    WHERE o.photo_id = p.photo_id
                    LIMIT 1
                ) AS o ON TRUE
                WHERE p.photo_id = %s
                """,
                (photo_id,),
            )
            row = cur.fetchone()

    if row is None:
        return None

    (
        pid, filename, source_path, taken_at, size_bytes, width, height,
        region_plate, region_suffix, plate_status,
        plate_table_number, plate_confidence,
        dino_run_id, dino_batch_id, dino_status, dino_best_id, dino_best_label,
        dino_score, dino_second_score, dino_margin, dino_confidence,
        dino_finished_at, dino_error,
        hybrid_run_id, hybrid_status, hybrid_original_id, hybrid_original_label,
        hybrid_final_id, hybrid_final_label, hybrid_changed, hybrid_old_score,
        hybrid_score, hybrid_margin, hybrid_neighbors, hybrid_finished_at,
        hybrid_error,
        override_address_id, override_legal, override_simple, override_source,
        override_plate, override_updated_at,
    ) = row

    plate_number = region_plate or plate_table_number

    dino = None
    if dino_run_id is not None:
        dino = {
            "run_id": int(dino_run_id),
            "batch_id": int(dino_batch_id) if dino_batch_id is not None else None,
            "status": dino_status,
            "best_id": dino_best_id,
            "best_label": dino_best_label,
            "score": dino_score,
            "second_score": dino_second_score,
            "margin": dino_margin,
            "confidence": dino_confidence,
            "finished_at": dino_finished_at,
            "error": dino_error,
        }

    hybrid = None
    if hybrid_run_id is not None:
        hybrid = {
            "run_id": int(hybrid_run_id),
            "status": hybrid_status,
            "original_id": hybrid_original_id,
            "original_label": hybrid_original_label,
            "final_id": hybrid_final_id,
            "final_label": hybrid_final_label,
            "changed_flag": bool(hybrid_changed),
            "differs_from_dino": bool(
                hybrid_original_id
                and hybrid_final_id
                and hybrid_final_id != hybrid_original_id
            ),
            "old_score": hybrid_old_score,
            "score": hybrid_score,
            "margin": hybrid_margin,
            "neighbors": hybrid_neighbors,
            "finished_at": hybrid_finished_at,
            "error": hybrid_error,
        }

    override = None
    if override_address_id is not None:
        override = {
            "address_id": int(override_address_id),
            "legal_address": override_legal,
            "simple_address": override_simple,
            "source": override_source,
            "plate_number": override_plate,
            "updated_at": override_updated_at,
        }

    if override is not None:
        final = {
            "label": override_simple or override_legal,
            "source": override_source or "override",
            "fingerprint_id": None,
        }
    elif hybrid is not None and hybrid["final_id"]:
        final = {
            "label": hybrid["final_label"],
            "source": "hybrid",
            "fingerprint_id": hybrid["final_id"],
        }
    elif dino is not None and dino["best_id"]:
        final = {
            "label": dino["best_label"],
            "source": "dino",
            "fingerprint_id": dino["best_id"],
        }
    else:
        final = {"label": None, "source": None, "fingerprint_id": None}

    return {
        "photo": {
            "photo_id": pid,
            "filename": filename,
            "source_path": source_path,
            "taken_at": taken_at,
            "size_bytes": size_bytes,
            "width": width,
            "height": height,
        },
        "plate": {
            "number": plate_number,
            "suffix": region_suffix,
            "status": plate_status,
            "confidence": plate_confidence,
        }
        if plate_number is not None
        else None,
        "dino": dino,
        "hybrid": hybrid,
        "arbitration": {"override": override, "final": final},
    }


def set_photo_address_override(photo_id: str, address_id: int) -> dict | None:
    """Create or replace the manual address of one photo."""

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.photo_address_overrides
                    (photo_id, address_id, source)
                VALUES (%s, %s, 'manual')
                ON CONFLICT (photo_id)
                DO UPDATE SET
                    address_id = EXCLUDED.address_id,
                    updated_at = CURRENT_TIMESTAMP,
                    source = 'manual',
                    plate_number = NULL
                RETURNING address_id
                """,
                (photo_id, int(address_id)),
            )
            row = cur.fetchone()

    return get_photo_address_override(photo_id) if row is not None else None


def clear_photo_address_override(photo_id: str) -> bool:
    """Remove the manual override; recognition data stays untouched."""

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                DELETE FROM public.photo_address_overrides
                WHERE photo_id = %s
                RETURNING photo_id
                """,
                (photo_id,),
            )
            return cur.fetchone() is not None


def suggest_terms(
    term: str, *, limit: int = 8, group: str | None = None
) -> list[dict]:
    """
    Search-bar suggestions from existing QWEN values.

    Matches tags, clients, brands and categories by substring (ILIKE) or
    trigram similarity (pg_trgm), so a slightly misspelled word still finds a
    real tag. Prefix matches rank first, then similarity, then usage count.

    `group` narrows address suggestions to the active top-panel tab. The photo
    values themselves stay corpus-wide; the grid query applies the same group
    filter, so picking one never shows photos from another group.

    One value may be a client AND a brand (or a tag): each role is returned as
    its own suggestion, otherwise picking it would silently filter only one
    side. Case variants are one suggestion with summed usage.
    """

    like = f"%{term}%"
    prefix = f"{term}%"

    # Параметры адресных подзапросов идут первыми: они расположены в SQL
    # раньше общего WHERE. Без группы фильтр не добавляется вовсе.
    address_group_sql = ""
    address_group_params: list[object] = []

    if group:
        address_group_sql = " AND panel_group = %s"
        address_group_params = [group, group]

    sql = """
        WITH values AS (
            SELECT 'tag' AS kind, tag AS value
            FROM public.photo_qwen AS q
            CROSS JOIN LATERAL jsonb_array_elements_text(
                CASE WHEN jsonb_typeof(q.tags) = 'array' THEN q.tags END
            ) AS tag
            WHERE tag <> ''
            UNION ALL
            SELECT 'client', client FROM public.photo_qwen
            WHERE client IS NOT NULL AND client <> ''
            UNION ALL
            SELECT 'brand', brand FROM public.photo_qwen
            WHERE brand IS NOT NULL AND brand <> ''
            UNION ALL
            SELECT 'category', category FROM public.photo_qwen
            WHERE category IS NOT NULL AND category <> ''
            UNION ALL
            SELECT 'address', simple_address FROM public.address_directory
            WHERE active AND simple_address <> ''
        """ + address_group_sql + """
            UNION ALL
            SELECT 'address', legal_address FROM public.address_directory
            WHERE active AND legal_address <> ''
        """ + address_group_sql + """
        ),
        grouped AS (
            SELECT lower(value) AS norm,
                   mode() WITHIN GROUP (ORDER BY value) AS value,
                   kind,
                   count(*) AS uses
            FROM values
            WHERE value ILIKE %s OR value %% %s
            GROUP BY lower(value), kind
        )
        SELECT value, kind, uses
        FROM grouped
        ORDER BY (norm LIKE lower(%s)) DESC,
                 similarity(norm, lower(%s)) DESC,
                 uses DESC,
                 norm
        LIMIT %s
    """

    # Запрещённые к выдаче слова не предлагаются в строке поиска даже если
    # остались в старых строках: запрашиваем с запасом и режем перед выдачей.
    try:
        from app.qwen.processor import forbidden_words
        from app.qwen.sanitize import contains_forbidden

        forbidden = forbidden_words()
    except Exception:  # noqa: BLE001 — настройка не должна ломать подсказки
        forbidden = []

    pool = limit + 12 if forbidden else limit

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                sql,
                (*address_group_params, like, term, prefix, term, pool),
            )
            rows = cur.fetchall()

    items = [
        {"value": row[0], "kind": row[1], "uses": int(row[2])}
        for row in rows
        if not contains_forbidden(row[0], forbidden)
    ]

    return items[:limit]


def search_matches(
    *,
    query: str,
    date_from: str | None = None,
    date_to: str | None = None,
    date_mode: str = "upload",
    group: str | None = None,
) -> dict:
    """
    Где встречается поисковый запрос — для подсветки панелей (владелец, 29.10.2026).

    Панель «Клиент/бренд» и список адресов остаются полными: подсветка не
    фильтрует, а отмечает строки, у которых есть фото по текущему запросу.
    Иначе, выбрав тег, человек не видел бы, к каким адресам он относится.

    Поиск тот же, что у грида (`_photo_where`): подстрока по имени файла,
    клиенту, бренду, категории, описанию, тегам и адресам, с учётом словаря
    алиасов. Значения клиента и бренда подтягиваются к каноническому имени,
    как в панели, иначе подсветка искала бы другое написание.

    Возвращаются только два множества: имена (`names` — клиенты, бренды и
    теги) и адресные слепки (`addresses`), по которым панель находит строки.
    """

    term = (query or "").strip()

    if not term:
        return {"names": [], "addresses": []}

    # Группа верхней панели — та же область, что у грида: подсветка не должна
    # показывать адреса из других закладок.
    group_addresses = None

    if group:
        from app.api import directory as directory_mod

        group_addresses = [
            f"addr:{value}" for value in directory_mod.address_ids_for_tab(group)
        ] or ["addr:-1"]

    where, params = _photo_where(
        query=term,
        date_from=date_from,
        date_to=date_to,
        date_mode=date_mode,
        group_addresses=group_addresses,
    )

    sql = (
        "WITH matched AS MATERIALIZED ("
        + _PHOTO_SELECT
        + where
        + "), values AS ("
        "  SELECT 'client' AS kind, client AS value FROM matched"
        "  WHERE client IS NOT NULL AND client <> ''"
        "  UNION ALL "
        "  SELECT 'brand', brand FROM matched"
        "  WHERE brand IS NOT NULL AND brand <> ''"
        "  UNION ALL "
        "  SELECT 'tag', tag FROM public.photo_qwen AS q"
        "  JOIN matched AS m ON m.photo_id = q.photo_id"
        "  CROSS JOIN LATERAL jsonb_array_elements_text("
        "    CASE WHEN jsonb_typeof(q.tags) = 'array' THEN q.tags END"
        "  ) AS tag"
        "  WHERE tag <> ''"
        "), named AS ("
        "  SELECT DISTINCT lower(COALESCE(a.canonical, v.value)) AS norm,"
        "         COALESCE(a.canonical, v.value) AS value"
        "  FROM values AS v"
        "  LEFT JOIN public.client_aliases AS a"
        "         ON LOWER(a.alias) = LOWER(v.value) AND a.kind = v.kind"
        ") "
        "SELECT 'name' AS kind, value FROM named"
        " UNION ALL "
        "SELECT 'address', address FROM matched"
        " WHERE address IS NOT NULL"
    )

    names: dict[str, str] = {}
    addresses: set[str] = set()

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)

            for kind, value in cur.fetchall():
                if kind == "name":
                    key = str(value).strip().lower()

                    if key:
                        names.setdefault(key, str(value).strip())
                else:
                    addresses.add(str(value))

    return {
        "names": [names[key] for key in sorted(names)],
        "addresses": sorted(addresses),
    }


# Общая часть запроса списка клиентов и брендов: одна строка на имя (с
# приведением регистра), счётчик фото и вид записи. Имя берётся по модальному
# написанию: варианты регистра — это один клиент, а фильтр всё равно
# регистронезависимый, и два ряда показали бы половинные счётчики.
#
# `kind` нужен и панели (бренд подписывается), и курсору: под одним и тем же
# именем могут стоять и клиент, и бренд.
_CLIENTS_GROUPED_SQL = """
    SELECT 'client' AS kind,
           {mode} AS name,
           count(*) AS count
    FROM qualified AS t
    LEFT JOIN public.client_aliases AS a
           ON LOWER(a.alias) = LOWER(t.client) AND a.kind = 'client'
    WHERE t.client IS NOT NULL AND t.client <> ''
    GROUP BY lower(COALESCE(a.canonical, t.client))
    UNION ALL
    SELECT 'brand' AS kind,
           {brand_mode} AS name,
           count(*) AS count
    FROM qualified AS t
    LEFT JOIN public.client_aliases AS a
           ON LOWER(a.alias) = LOWER(t.brand) AND a.kind = 'brand'
    WHERE t.brand IS NOT NULL AND t.brand <> ''
    GROUP BY lower(COALESCE(a.canonical, t.brand))
"""


def list_clients(
    *,
    limit: int = 100,
    cursor: str | None = None,
    addresses: list[str] | None = None,
    recognized_only: bool = True,
) -> tuple[list[dict], str | None]:
    """
    Клиенты и бренды с числом фото — постранично, для правой панели.

    Возвращает страницу и курсор продолжения. Сортировка идёт по имени, имя
    уникально (клиент и бренд с одним названием — одна строка), поэтому курсор
    задаётся именем в нижнем регистре.

    Aliased raw values are folded into their canonical name (client_aliases).
    With ``addresses`` the list is narrowed to clients present on those
    addresses (client-priority mode) and counts follow the same predicate as
    the grid.

    Считается по компактному источнику: раньше здесь стояла полная
    `_PHOTO_SELECT`, которая на каждое фото считала ещё подсказку, второй адрес
    и метаданные QWEN, а нужны были только клиент, бренд и признак
    распознавания.
    """

    where_sql, where_params = _photo_where(
        addresses=addresses,
        recognized_only=recognized_only,
        # Порог уже применён в источнике: не считать сходство и отрыв заново.
        address_expr="t.addr_fp",
    )
    extra = where_sql.removeprefix(" WHERE ")

    if extra:
        extra = " AND (" + extra + ")"

    # Отбор применяется один раз, до разветвления на клиентов и брендов:
    # в обеих ветках UNION он дал бы двойной набор плейсхолдеров и двойной
    # проход по корпусу. MATERIALIZED — чтобы общий набор считался один раз,
    # а не по разу на ветку.
    qualified = (
        "SELECT t.photo_id, t.client, t.brand "
        "FROM src AS t "
        "LEFT JOIN public.photo_address_overrides AS ov "
        "       ON ov.photo_id = t.photo_id "
        "WHERE (t.addr_fp IS NOT NULL OR ov.address_id IS NOT NULL)"
        + extra
    )

    decoded = decode_cursor(cursor) if cursor else None
    # Скрытые пункты не должны потреблять слоты страницы или попадать в курсор.
    # Фильтр действует только на список client/brand; raw значения QWEN и tags
    # остаются нетронутыми, а возвращаемое name сохраняет точное значение для выбора.
    # Короткие написания (≤3 букв или односложные) неинформативны как фильтры,
    # поэтому их тоже не показываем. Юридические формы схлопываются алиасами:
    # `ООО «Рога»` → `Рога`, поэтому в панели остаётся одно каноническое имя.
    paging_sql = (
        "WHERE name !~ '[0-9]' "
        "AND btrim(regexp_replace(lower(name), "
        "'(^|[[:space:][:punct:]])(ооо|оао|зао|пао|ао|ип|ано|нко|мкп|гуп|муп|ao|llc|ltd|inc|[а-яёa-z]\\.?)"
        "([[:space:][:punct:]]|$)', ' ', 'g')) <> ''"
        " AND length(regexp_replace(lower(name), '[^[:alpha:]]', '', 'g')) > 3"
        " AND regexp_count(lower(name), '[аеёиоуыэюяaeiouy]+') > 1"
    )
    paging_params: list[object] = []

    if decoded is not None:
        # Имена уникальны, поэтому для продолжения достаточно имени.
        name_key = decoded[0] if isinstance(decoded, tuple) else decoded
        paging_sql += " AND sort_key > %s"
        paging_params.append(str(name_key))

    # На страницу запрашиваем на одну строку больше: если она пришла, значит
    # есть продолжение, и её курсор отдаём клиенту как «дальше».
    sql = (
        "WITH src AS ("
        + _verdict_source_sql(with_qwen=True)
        + "), qualified AS MATERIALIZED ("
        + qualified
        + "), grouped AS ("
        + _CLIENTS_GROUPED_SQL.format(
            mode="mode() WITHIN GROUP (ORDER BY COALESCE(a.canonical, t.client))",
            brand_mode="mode() WITHIN GROUP (ORDER BY COALESCE(a.canonical, t.brand))",
        )
        + "), unique_names AS ("
        # Одно имя показываем один раз, даже если оно есть и среди клиентов, и
        # среди брендов: в панели это один пункт списка, а не два. При
        # совпадении берём клиента — тогда и счётчик, и фильтр по клику
        # относятся к одному и тому же.
        "   SELECT DISTINCT ON (lower(name)) kind, name, count"
        "   FROM grouped"
        "   ORDER BY lower(name), (kind = 'client') DESC"
        ") "
        # Ключ сортировки объявляется отдельным слоем: в WHERE псевдоним
        # выходного столбца PostgreSQL не видит.
        "SELECT kind, name, count, sort_key FROM ("
        "   SELECT kind, name, count, lower(name) AS sort_key FROM unique_names"
        ") AS page "
        + paging_sql
        + " ORDER BY sort_key LIMIT %s"
    )

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, where_params + paging_params + [limit + 1])
            rows = cur.fetchall()

    items = [
        {"kind": row[0], "name": row[1], "count": int(row[2])}
        for row in rows[:limit]
    ]
    next_cursor = None

    if len(rows) > limit:
        last = rows[limit - 1]
        # Ключ продолжения берём из SQL (lower в базе), а не считаем в Python:
        # правила регистра у них могут расходиться на редких символах.
        next_cursor = encode_cursor(last[3], last[1])

    return items, next_cursor


def list_client_aliases(kind: str = "client") -> list[dict]:
    """
    One alias dictionary. `kind` is 'client' or 'brand' (schema/035).

    Brands are normalised exactly like clients: QWEN invents strings for both.
    """

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT alias, canonical, kind FROM public.client_aliases "
                "WHERE kind = %s ORDER BY lower(alias)",
                (kind,),
            )
            return [
                {"alias": row[0], "canonical": row[1], "kind": row[2]}
                for row in cur.fetchall()
            ]


def upsert_client_alias(
    alias: str,
    canonical: str,
    *,
    kind: str = "client",
    actor: str | None = None,
) -> dict:
    with get_connection() as conn:
        with conn.cursor() as cur:
            # Case-insensitive lookup: "Сбер" and "сбер" are the same alias,
            # and the facet join is case-insensitive too. Prefer an exact
            # spelling when it already exists.
            cur.execute(
                "SELECT alias, canonical FROM public.client_aliases "
                "WHERE kind = %s AND LOWER(alias) = LOWER(%s) "
                "ORDER BY (alias = %s) DESC, alias LIMIT 1",
                (kind, alias, alias),
            )
            row = cur.fetchone()

            if row is not None:
                existing_alias, old = row
                cur.execute(
                    "UPDATE public.client_aliases SET canonical = %s "
                    "WHERE kind = %s AND alias = %s",
                    (canonical, kind, existing_alias),
                )
            else:
                old = None
                cur.execute(
                    """
                    INSERT INTO public.client_aliases (alias, canonical, kind)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (kind, alias) DO UPDATE
                        SET canonical = EXCLUDED.canonical
                    """,
                    (alias, canonical, kind),
                )

            _record_alias_audit(
                cur,
                actor=actor,
                alias=alias,
                kind=kind,
                canonical_old=old,
                canonical_new=canonical,
                action="update" if old is not None else "create",
            )

    return {"alias": alias, "canonical": canonical, "kind": kind}


def delete_client_alias(
    alias: str,
    *,
    kind: str = "client",
    actor: str | None = None,
) -> bool:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT canonical FROM public.client_aliases "
                "WHERE kind = %s AND alias = %s",
                (kind, alias),
            )
            row = cur.fetchone()

            if row is None:
                return False

            cur.execute(
                "DELETE FROM public.client_aliases WHERE kind = %s AND alias = %s",
                (kind, alias),
            )
            deleted = cur.rowcount == 1

            if deleted:
                _record_alias_audit(
                    cur,
                    actor=actor,
                    alias=alias,
                    kind=kind,
                    canonical_old=row[0],
                    canonical_new=None,
                    action="delete",
                )

            return deleted


def _record_alias_audit(
    cur, *, actor, alias, kind, canonical_old, canonical_new, action
) -> None:
    cur.execute(
        """
        INSERT INTO public.client_alias_audit
            (actor, alias, kind, canonical_old, canonical_new, action)
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (actor, alias, kind, canonical_old, canonical_new, action),
    )


def list_client_alias_audit(
    *, limit: int = 100, kind: str | None = None
) -> list[dict]:
    limit = max(1, min(int(limit), 500))

    sql = (
        "SELECT audit_id, actor, alias, canonical_old, canonical_new, "
        "action, created_at, COALESCE(kind, 'client') "
        "FROM public.client_alias_audit"
    )
    params: list[object] = []

    if kind is not None:
        # Старые записи не имеют kind и относятся к клиентам.
        sql += " WHERE COALESCE(kind, 'client') = %s"
        params.append(kind)

    sql += " ORDER BY audit_id DESC LIMIT %s"
    params.append(limit)

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()

    return [
        {
            "audit_id": int(row[0]),
            "actor": row[1],
            "alias": row[2],
            "canonical_old": row[3],
            "canonical_new": row[4],
            "action": row[5],
            "created_at": row[6],
            "kind": row[7],
        }
        for row in rows
    ]


def client_alias_map() -> dict[str, str]:
    """
    lower(alias) -> canonical for both kinds, clients first.

    Used by the suggestion line to merge spellings already mapped in the
    audited dictionary. Brand aliases fill gaps but never override a client
    mapping of the same string.
    """

    mapping: dict[str, str] = {}

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT lower(alias), canonical FROM public.client_aliases "
                "ORDER BY (kind = 'client') DESC, alias"
            )
            rows = cur.fetchall()

    for alias, canonical in rows:
        mapping.setdefault(alias, canonical)

    # Само каноническое имя тоже участвует в склейке: иначе самая частая
    # строка группы не объединится со своими вариантами-алиасами.
    for _, canonical in rows:
        mapping.setdefault(str(canonical).lower(), canonical)

    return mapping


def list_qwen_client_names() -> list[dict]:
    """Distinct client/brand strings QWEN produced, alphabetical, with counts."""

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT kind, name, count(*) AS n
                FROM (
                    SELECT 'client' AS kind, client AS name
                    FROM public.photo_qwen WHERE client IS NOT NULL AND client <> ''
                    UNION ALL
                    SELECT 'brand' AS kind, brand AS name
                    FROM public.photo_qwen WHERE brand IS NOT NULL AND brand <> ''
                ) AS t
                GROUP BY kind, name
                ORDER BY lower(name), kind
                """
            )
            return [
                {"kind": row[0], "name": row[1], "count": int(row[2])}
                for row in cur.fetchall()
            ]


# ---------------------------------------------------------------------------
# Collections / bookmarks
# ---------------------------------------------------------------------------


# One scope owns exactly one member type; the API rejects a mismatch instead
# of letting a "photos" collection contain clients (its count would then
# disagree with the grid).
COLLECTION_MEMBER_TYPES = {
    "addresses": "address",
    "clients": "client",
    "photos": "photo",
}


def member_type_for_scope(scope: str | None) -> str | None:
    return COLLECTION_MEMBER_TYPES.get(str(scope)) if scope else None


def _collection_row(row) -> dict:
    return {
        "collection_id": int(row[0]),
        "name": row[1],
        "kind": row[2],
        "client": row[3],
        "scope": row[4],
        "created_at": row[5],
        "members": int(row[6]),
    }


def list_collections(user_id: str | None = None) -> list[dict]:
    sql = """
        SELECT
            c.collection_id,
            c.name,
            c.kind,
            c.client,
            c.scope,
            c.created_at,
            (
                SELECT count(*)
                FROM public.collection_members AS m
                WHERE m.collection_id = c.collection_id
                  AND m.member_type = CASE c.scope
                        WHEN 'addresses' THEN 'address'
                        WHEN 'clients' THEN 'client'
                        ELSE 'photo'
                      END
            ) AS members
        FROM public.collections AS c
    """
    params: list[object] = []

    # A user identity scopes the list to its owner; None (service token / auth
    # disabled) keeps the system-wide view.
    if user_id is not None:
        sql += " WHERE c.user_id = %s"
        params.append(user_id)

    sql += " ORDER BY lower(c.name)"

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return [_collection_row(row) for row in cur.fetchall()]


def collection_address_members() -> dict[int, list[str]]:
    """
    Значения адресных подборок — для фильтра по группам верхней панели.

    Подборка хранит только значения (`addr:<id>`), поэтому принадлежность к
    группе считается по её адресам, а не хранится отдельно: адрес могли
    переимпортировать, и группа у него сменится вместе с данными.
    """

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT cm.collection_id, cm.member_value
                FROM public.collection_members AS cm
                JOIN public.collections AS c
                  ON c.collection_id = cm.collection_id
                WHERE cm.member_type = 'address'
                """
            )
            rows = cur.fetchall()

    result: dict[int, list[str]] = {}

    for collection_id, value in rows:
        result.setdefault(int(collection_id), []).append(str(value))

    return result


def collection_panel_filter(
    collection_ids: list[int] | None,
) -> tuple[set[str] | None, list[str]]:
    """
    Состав подборок для панели адресов: её адреса и её клиенты.

    Возвращает `(адресные значения | None, клиенты)`. `None` вместо набора
    значений означает «адресных подборок среди запрошенных нет» — тогда панель
    по адресам не сужается. Клиенты отдаются отдельно: их отбор идёт через
    фотографии (`_photo_where(clients=...)`), а не по справочнику адресов.
    Подборки фотографий (`member_type='photo'`) панель адресов не сужают.
    """

    # Обработчик маршрута вызывают и напрямую (тесты, скрипты): тогда вместо
    # None приходит объект FastAPI-значения по умолчанию, и без проверки типа
    # уходил бы лишний запрос в базу.
    ids = (
        [int(value) for value in collection_ids]
        if isinstance(collection_ids, (list, tuple, set))
        else []
    )

    if not ids:
        return None, []

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT cm.member_type, cm.member_value
                FROM public.collection_members AS cm
                JOIN public.collections AS c
                  ON c.collection_id = cm.collection_id
                WHERE cm.collection_id = ANY(%s)
                """,
                (ids,),
            )
            rows = cur.fetchall()

    addresses: set[str] | None = None
    clients: list[str] = []

    for member_type, value in rows:
        text = str(value)

        if member_type == "address":
            if addresses is None:
                addresses = set()
            addresses.add(text)
        elif member_type == "client" and text not in clients:
            clients.append(text)

    return addresses, clients


def get_collection(collection_id: int, user_id: str | None = None) -> dict | None:
    sql = """
        SELECT
            c.collection_id, c.name, c.kind, c.client, c.scope, c.created_at,
            (
                SELECT count(*)
                FROM public.collection_members AS m
                WHERE m.collection_id = c.collection_id
                  AND m.member_type = CASE c.scope
                        WHEN 'addresses' THEN 'address'
                        WHEN 'clients' THEN 'client'
                        ELSE 'photo'
                      END
            ) AS members
        FROM public.collections AS c
        WHERE c.collection_id = %s
    """
    params: list[object] = [collection_id]

    if user_id is not None:
        sql += " AND c.user_id = %s"
        params.append(user_id)

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            row = cur.fetchone()

    return _collection_row(row) if row is not None else None


def create_collection(
    *,
    name: str,
    kind: str = "Моя",
    client: str | None = None,
    scope: str = "photos",
    user_id: str | None = None,
) -> dict:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.collections (name, kind, client, scope, user_id)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING collection_id
                """,
                (name, kind, client, scope, user_id),
            )
            collection_id = int(cur.fetchone()[0])

            cur.execute(
                """
                SELECT c.collection_id, c.name, c.kind, c.client, c.scope,
                       c.created_at, 0 AS members
                FROM public.collections AS c
                WHERE c.collection_id = %s
                """,
                (collection_id,),
            )
            return _collection_row(cur.fetchone())


def delete_collection(collection_id: int, user_id: str | None = None) -> bool:
    sql = "DELETE FROM public.collections WHERE collection_id = %s"
    params: list[object] = [collection_id]

    if user_id is not None:
        sql += " AND user_id = %s"
        params.append(user_id)

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.rowcount == 1


def collection_member_values(
    collection_id: int,
    member_type: str = "photo",
) -> list[str]:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT member_value
                FROM public.collection_members
                WHERE collection_id = %s AND member_type = %s
                ORDER BY member_value
                """,
                (collection_id, member_type),
            )
            return [row[0] for row in cur.fetchall()]


COLLECTION_LIMITS = {"client": 100, "address": 1000, "photo": 5000}


def add_collection_members(
    collection_id: int,
    *,
    member_type: str,
    values: list[str],
) -> int:
    if not values:
        return 0

    limit = COLLECTION_LIMITS.get(member_type)

    if limit is None:
        raise ValueError(f"unknown member type: {member_type}")

    with get_connection() as conn:
        with conn.cursor() as cur:
            # Не даём подборке вырасти за лимиты панелей: иначе применение
            # такой подборки упирается в 422 списковых параметров.
            cur.execute(
                "SELECT member_value FROM public.collection_members "
                "WHERE collection_id = %s AND member_type = %s",
                (collection_id, member_type),
            )
            existing = {row[0] for row in cur.fetchall()}
            fresh = {value for value in values if value not in existing}

            if len(existing) + len(fresh) > limit:
                raise ValueError(
                    f"collection limit is {limit} {member_type} values"
                )

            cur.executemany(
                """
                INSERT INTO public.collection_members (
                    collection_id, member_type, member_value
                )
                VALUES (%s, %s, %s)
                ON CONFLICT DO NOTHING
                """,
                [(collection_id, member_type, value) for value in values],
            )
            inserted = cur.rowcount

            cur.execute(
                "UPDATE public.collections SET updated_at = CURRENT_TIMESTAMP "
                "WHERE collection_id = %s",
                (collection_id,),
            )

            return inserted


def remove_collection_members(
    collection_id: int,
    *,
    member_type: str,
    values: list[str],
) -> int:
    if not values:
        return 0

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                DELETE FROM public.collection_members
                WHERE collection_id = %s
                  AND member_type = %s
                  AND member_value = ANY(%s)
                """,
                (collection_id, member_type, values),
            )
            return cur.rowcount


# «Избранное» из поиска похожих: на каждого пользователя — служебная
# фото-подборка. Отдельная таблица не нужна: фото-подборки уже фильтруют
# грид через collection_id (schema/009), лимит фото-членов — 5000.
FAVORITES_COLLECTION_NAME = "Избранные фото"


def favorites_collection_id(user_id: str, *, create: bool = False) -> int | None:
    """
    Id служебной фото-подборки пользователя.

    По умолчанию только читает: GET /favorites не должен создавать записи.
    Подборка создаётся при первом добавлении фото (`create=True`), под
    advisory-локом — два параллельных POST не сделают две служебные подборки.
    """

    lock_key = f"favorites:{user_id}"

    with get_connection() as conn:
        with conn.cursor() as cur:
            if create:
                cur.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s))",
                    (lock_key,),
                )

            cur.execute(
                """
                SELECT collection_id FROM public.collections
                WHERE user_id = %s AND name = %s AND scope = 'photos'
                ORDER BY collection_id
                LIMIT 1
                """,
                (user_id, FAVORITES_COLLECTION_NAME),
            )
            row = cur.fetchone()
            if row is not None:
                return int(row[0])

            if not create:
                return None

            cur.execute(
                """
                INSERT INTO public.collections (name, kind, scope, user_id)
                VALUES (%s, 'Моя', 'photos', %s)
                RETURNING collection_id
                """,
                (FAVORITES_COLLECTION_NAME, user_id),
            )
            return int(cur.fetchone()[0])


def favorites_photo_ids(user_id: str, *, create: bool = False) -> list[str]:
    """
    Избранные фото пользователя, детерминированно по photo_id.

    JOIN с photos скрывает «фантомные» members, оставшиеся после удаления
    снимка: счётчик и грид должны показывать один и тот же набор.
    """

    collection_id = favorites_collection_id(user_id, create=create)

    if collection_id is None:
        return []

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT m.member_value
                FROM public.collection_members AS m
                JOIN public.photos AS p
                  ON p.photo_id = m.member_value
                WHERE m.collection_id = %s AND m.member_type = 'photo'
                ORDER BY m.member_value
                """,
                (collection_id,),
            )
            return [str(row[0]) for row in cur.fetchall()]


def add_favorite_photos(user_id: str, photo_ids: list[str]) -> list[str]:
    """Добавить фото в избранное (дубликаты пропускаются)."""

    if not photo_ids:
        return favorites_photo_ids(user_id)

    # Не пишем в избранное id, которых нет в photos: иначе счётчик
    # расходится с гридом, а архивы/ссылки ссылаются в пустоту.
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT photo_id FROM public.photos WHERE photo_id = ANY(%s)",
                (photo_ids,),
            )
            known = {str(row[0]) for row in cur.fetchall()}

    if any(photo_id not in known for photo_id in photo_ids):
        raise ValueError("unknown photo_id")

    collection_id = favorites_collection_id(user_id, create=True)

    if collection_id is None:
        raise RuntimeError("favorites collection was not created")

    add_collection_members(collection_id, member_type="photo", values=photo_ids)
    return favorites_photo_ids(user_id)


def remove_favorite_photos(user_id: str, photo_ids: list[str]) -> list[str]:
    """Убрать фото из избранного; подборку не создаёт."""

    collection_id = favorites_collection_id(user_id)

    if collection_id is None:
        return []

    remove_collection_members(
        collection_id, member_type="photo", values=photo_ids
    )
    return favorites_photo_ids(user_id)


def photo_sources(photo_ids: list[str]) -> dict[str, dict]:
    """
    {photo_id: {source_path, filename}} for the registered ids.

    One query for a whole selection: the ZIP download needs many rows at once.
    Unknown ids are simply absent from the result.
    """

    ids = [item for item in photo_ids if item]

    if not ids:
        return {}

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT photo_id, source_path, filename "
                "FROM public.photos WHERE photo_id = ANY(%s)",
                (ids,),
            )
            rows = cur.fetchall()

    return {
        row[0]: {"source_path": row[1], "filename": row[2]}
        for row in rows
    }


def get_photo_source(photo_id: str) -> dict | None:
    """
    Return the registered source path/metadata for one photo.

    The path comes from the database registration; it is never taken from
    client input.
    """

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT source_path, filename, container_format "
                "FROM public.photos WHERE photo_id = %s",
                (photo_id,),
            )
            row = cur.fetchone()

    if row is None:
        return None

    return {
        "source_path": row[0],
        "filename": row[1],
        "container_format": row[2],
    }


# ---------------------------------------------------------------------------
# DINO batches / runs and HYBRID runs (read-only status views)
# ---------------------------------------------------------------------------


def _as_dino_batch(row) -> DinoBatchSummary:
    return DinoBatchSummary(
        batch_id=row[0],
        run_type=row[1],
        status=row[2],
        total_count=row[3],
        completed_count=row[4],
        failed_count=row[5],
        created_at=row[6],
        finished_at=row[7],
    )


def list_dino_batches(
    *,
    limit: int,
    cursor: int | None = None,
) -> tuple[list[DinoBatchSummary], int | None]:
    """Return DINO batches ordered by batch_id (newest last)."""

    sql = (
        "SELECT batch_id, run_type, status, total_count, "
        "completed_count, failed_count, created_at, finished_at "
        "FROM public.dino_batches"
    )
    params: list[object] = []

    if cursor is not None:
        sql += " WHERE batch_id > %s"
        params.append(cursor)

    sql += " ORDER BY batch_id LIMIT %s"
    params.append(limit + 1)

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()

    has_next = len(rows) > limit
    rows = rows[:limit]

    items = [_as_dino_batch(row) for row in rows]
    next_cursor = items[-1].batch_id if has_next and items else None

    return items, next_cursor


def get_dino_batch(batch_id: int) -> DinoBatchSummary | None:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT batch_id, run_type, status, total_count, "
                "completed_count, failed_count, created_at, finished_at "
                "FROM public.dino_batches WHERE batch_id = %s",
                (batch_id,),
            )
            row = cur.fetchone()

    return _as_dino_batch(row) if row is not None else None


def list_dino_runs(
    *,
    batch_id: int,
    limit: int,
    cursor: int | None = None,
) -> tuple[list[DinoRunSummary], int | None]:
    """Return the runs of one DINO batch ordered by run_id."""

    sql = (
        "SELECT run_id, photo_id, run_type, status, dino_best_id, "
        "dino_score, dino_confidence, dino_status, dino_time_sec, "
        "error_message, finished_at "
        "FROM public.dino_runs WHERE batch_id = %s"
    )
    params: list[object] = [batch_id]

    if cursor is not None:
        sql += " AND run_id > %s"
        params.append(cursor)

    sql += " ORDER BY run_id LIMIT %s"
    params.append(limit + 1)

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()

    has_next = len(rows) > limit
    rows = rows[:limit]

    items = [
        DinoRunSummary(
            run_id=row[0],
            photo_id=row[1],
            run_type=row[2],
            status=row[3],
            dino_best_id=row[4],
            dino_score=row[5],
            dino_confidence=row[6],
            dino_status=row[7],
            dino_time_sec=row[8],
            error_message=row[9],
            finished_at=row[10],
        )
        for row in rows
    ]

    next_cursor = items[-1].run_id if has_next and items else None

    return items, next_cursor


def list_hybrid_runs(
    *,
    limit: int,
    cursor: int | None = None,
) -> tuple[list[HybridRunSummary], int | None]:
    """Return HYBRID runs ordered by hybrid_run_id."""

    sql = (
        "SELECT hybrid_run_id, dino_batch_id, status, total_count, "
        "completed_count, failed_count, created_at, finished_at "
        "FROM public.hybrid_runs"
    )
    params: list[object] = []

    if cursor is not None:
        sql += " WHERE hybrid_run_id > %s"
        params.append(cursor)

    sql += " ORDER BY hybrid_run_id LIMIT %s"
    params.append(limit + 1)

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()

    has_next = len(rows) > limit
    rows = rows[:limit]

    items = [
        HybridRunSummary(
            hybrid_run_id=row[0],
            dino_batch_id=row[1],
            status=row[2],
            total_count=row[3],
            completed_count=row[4],
            failed_count=row[5],
            created_at=row[6],
            finished_at=row[7],
        )
        for row in rows
    ]

    next_cursor = items[-1].hybrid_run_id if has_next and items else None

    return items, next_cursor


# ---------------------------------------------------------------------------
# Saved searches (bookmarked GRID filters)
# ---------------------------------------------------------------------------


def _saved_search_row(row) -> dict:
    return {
        "search_id": int(row[0]),
        "name": row[1],
        "filters": row[2] or {},
        "created_at": row[3],
    }


def list_saved_searches(user_id: str | None = None) -> list[dict]:
    sql = """
        SELECT search_id, name, filters, created_at
        FROM public.saved_searches
    """
    params: list[object] = []

    if user_id is not None:
        sql += " WHERE user_id = %s"
        params.append(user_id)

    sql += " ORDER BY lower(name)"

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return [_saved_search_row(row) for row in cur.fetchall()]


def create_saved_search(
    *,
    name: str,
    filters: dict,
    user_id: str | None = None,
) -> dict:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.saved_searches (name, filters, user_id)
                VALUES (%s, %s, %s)
                RETURNING search_id, name, filters, created_at
                """,
                (name, Json(filters or {}), user_id),
            )
            return _saved_search_row(cur.fetchone())


def delete_saved_search(search_id: int, user_id: str | None = None) -> bool:
    sql = "DELETE FROM public.saved_searches WHERE search_id = %s"
    params: list[object] = [search_id]

    if user_id is not None:
        sql += " AND user_id = %s"
        params.append(user_id)

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.rowcount == 1


# ---------------------------------------------------------------------------
# Per-manager UI state
# ---------------------------------------------------------------------------


def get_manager_selection(user_id: str) -> dict | None:
    """Return the stored state blob for one user, or None when absent."""

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT state FROM public.manager_selections WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()

    return row[0] if row is not None else None


def save_manager_selection(user_id: str, state: dict) -> None:
    """Upsert the state blob for one user."""

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.manager_selections (user_id, state)
                VALUES (%s, %s)
                ON CONFLICT (user_id) DO UPDATE
                    SET state = EXCLUDED.state,
                        updated_at = CURRENT_TIMESTAMP
                """,
                (user_id, Json(state or {})),
            )


def qwen_address_choices() -> list[dict]:
    """
    Адреса, к которым HYBRID отнёс фото: для выбора в запуске описания.

    Адрес считается так же, как в гриде: ручное переопределение важнее
    вердикта, вердикт — последний завершённый HYBRID с активным слепком.
    Фото без адреса в список не попадают — их можно прогнать без фильтра.
    """

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                WITH resolved AS (
                    SELECT p.photo_id,
                           COALESCE(
                               (SELECT ov.address_id
                                  FROM public.photo_address_overrides AS ov
                                 WHERE ov.photo_id = p.photo_id),
                               verdict.address_id
                           ) AS address_id
                    FROM public.photos AS p
                    LEFT JOIN LATERAL (
                        SELECT af.address_id
                        FROM public.hybrid_results AS h
                        JOIN public.address_fingerprints AS af
                          ON af.fingerprint_id = h.hybrid_final_id AND af.active
                        JOIN public.fingerprints AS fp
                          ON fp.fingerprint_id = af.fingerprint_id AND fp.active
                        WHERE h.photo_id = p.photo_id AND h.status = 'DONE'
                        ORDER BY h.hybrid_run_id DESC
                        LIMIT 1
                    ) AS verdict ON TRUE
                )
                SELECT r.address_id,
                       COALESCE(d.simple_address, d.legal_address) AS name,
                       count(*) AS photos
                FROM resolved AS r
                JOIN public.address_directory AS d
                  ON d.address_id = r.address_id AND d.active
                WHERE r.address_id IS NOT NULL
                GROUP BY r.address_id, COALESCE(d.simple_address, d.legal_address)
                ORDER BY count(*) DESC, name
                """
            )
            return [
                {"address_id": int(row[0]), "name": row[1], "photos": int(row[2])}
                for row in cur.fetchall()
            ]


def qwen_run_timeline() -> dict:
    """
    Время старта, пауза и оценка остатка для карточки описаний.

    Старт — самое раннее `started_at` активных заданий QWEN; пауза хранится
    в `app_settings.qwen_paused_at` (её ставит маршрут паузы). Ожидание —
    фактическое среднее время последних 200 описаний × длина очереди:
    точнее любой константы, но всё равно «≈» (щиты читаются по-разному).
    """

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FILTER (WHERE status = 'PENDING'), "
                "       count(*) FILTER (WHERE status = 'RUNNING'), "
                "       count(*) FILTER (WHERE status = 'PAUSED'), "
                "       min(started_at) FILTER ("
                "           WHERE status IN ('PENDING', 'RUNNING', 'PAUSED')) "
                "FROM public.job_queue WHERE job_type = 'QWEN_PHOTO'"
            )
            pending, running, paused, started_at = cur.fetchone()

            cur.execute(
                "SELECT avg(qwen_time_sec) FROM ("
                "    SELECT qwen_time_sec FROM public.photo_qwen"
                "    WHERE qwen_time_sec IS NOT NULL AND qwen_time_sec > 0"
                "    ORDER BY finished_at DESC NULLS LAST"
                "    LIMIT 200"
                ") AS recent"
            )
            average = cur.fetchone()[0]

            cur.execute(
                "SELECT count(*) FROM public.job_queue "
                "WHERE job_type = 'QWEN_PHOTO' AND status = 'RUNNING' "
                "  AND (started_at IS NULL "
                "       OR started_at < CURRENT_TIMESTAMP - interval '30 minutes')"
            )
            stuck = int(cur.fetchone()[0])

    try:
        from app import settings_store

        paused_at = settings_store.get("qwen_paused_at")
    except Exception:  # noqa: BLE001 - настройка не должна ломать статистику
        paused_at = None

    active = int(pending) + int(running)

    return {
        "started_at": started_at,
        "paused": bool(paused),
        "paused_at": paused_at,
        "pending": int(pending),
        "running": int(running),
        "paused_count": int(paused),
        "eta_seconds": (
            round(float(average) * active) if average and active else None
        ),
        "stuck": stuck,
    }

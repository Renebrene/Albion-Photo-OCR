"""
Качество сортировки за все периоды (вкладка «Качество» технического раздела).

Отличие от `recognition_quality_live`: там сводка строится по одному
HYBRID-прогону и по «сырому» `hybrid_final_id`. Здесь:

* берутся **все фото** базы, а вердикт дедуплицируется по `photo_id`
  (последний `DONE` по `finished_at`, затем по `hybrid_run_id`);
* эталон — подпись в имени файла (`scripts/evaluate_sorting.expected_address`);
* назначенный адрес — ручное исправление (`photo_address_overrides`), иначе
  доверенный вердикт HYBRID с учётом порогов `low_score` / `min_margin`;
* к эталону и предсказанию применяются те же корректировки, что и в
  офлайн-отчётах: канонические адреса, варианты названий из
  `data/experiments/label_variants_run4.json` и известные ошибочные подписи;
* «Требуют проверки» не смешивается с ошибками (см. docs/recognition_quality.md);
* на каждый адрес выдаётся путаница в процентах и рекомендация по улучшению.

Модуль не пишет в базу. Тяжёлые импорты сделаны ленивыми, чтобы тесты могли
проверять чистую функцию `build_all_snapshot` без PostgreSQL.
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from app.ingest.database import get_connection

VARIANTS_PATH = Path("data/experiments/label_variants_run4.json")

# Пороги для рекомендаций. Значения подобраны по отчётам
# data/reports/batch_stats_*.md и labeled_error_table_*.md.
_MIN_LABELS_FOR_ACCURACY = 20
_LOW_ACCURACY = 0.75
_CRITICAL_ACCURACY = 0.50
_MIN_LABELS_FOR_FINGERPRINT = 5
_SMALL_FINGERPRINT_RATIO = 0.25
_DOMINANT_CONFUSION_SHARE = 0.10
_DOMINANT_CONFUSION_COUNT = 3
_NEIGHBOR_DOMINANCE = 0.50
_NO_DINO_SHARE = 0.30
_REVIEW_SHARE = 0.20

_SEVERITY_ORDER = {"critical": 0, "warning": 1, "info": 2}


def _load_variants(canonical: dict[int, int]) -> dict[int, set[int]]:
    """Допустимые варианты адреса: файл + канонизация обоих сторон."""

    result: dict[int, set[int]] = {}

    try:
        raw = json.loads(VARIANTS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return result

    for key, values in raw.items():
        try:
            target = canonical.get(int(key), int(key))
            accepted = {canonical.get(int(value), int(value)) for value in values}
        except (TypeError, ValueError):
            continue

        result[target] = accepted | {target}

    return result


def _address_name_pairs() -> dict[int, tuple[str, str]]:
    """Справочник: (короткое название, полное юридическое) по адресу."""

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT address_id, simple_address, legal_address"
                " FROM public.address_directory WHERE active"
            )
            rows = cur.fetchall()

    result: dict[int, tuple[str, str]] = {}

    for address_id, simple, legal in rows:
        short = str(simple or "").strip()
        full = str(legal or "").strip()
        result[int(address_id)] = (
            short or full or str(address_id),
            full or short or str(address_id),
        )

    return result


def _legal_addresses() -> list[tuple[int, str, str]]:
    """
    Юридические названия справочника для поиска подписи в имени файла.

    Часть адресов в интерфейсе имеет короткое `simple_address`, но файлы
    подписаны юридическим именем. Без этого прохода такие фото попадают в
    «нет подписанных кадров» хотя подпись у них есть.
    """

    from app.refine.logic import skeleton

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT address_id, legal_address FROM public.address_directory"
                " WHERE active"
            )
            rows = cur.fetchall()

    result: list[tuple[int, str, str]] = []

    for address_id, legal in rows:
        name = skeleton(legal or "")

        if name:
            result.append((int(address_id), name, str(legal or "")))

    return result


def _screen_address_ids() -> set[int]:
    """Активные адреса закладки «Экраны» — по строке на каждый в таблице."""

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT address_id FROM public.address_directory"
                " WHERE active AND scope = 'screens'"
            )
            return {int(row[0]) for row in cur.fetchall()}


def load_all_rows(mode: str = "current") -> tuple[list[dict[str, Any]], dict[int, int]]:
    """
    Все фото с последним вердиктом и размеры активных слепков.

    `mode="current"` — только текущие вердикты `DONE`, `mode="history"` —
    также `SUPERSEDED` (полная история за все прогоны).
    """

    statuses = ("'DONE'", "'DONE', 'SUPERSEDED'") if mode == "history" else ("'DONE'",)
    status_sql = ", ".join(statuses)

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                WITH latest AS (
                    SELECT DISTINCT ON (h.photo_id)
                           h.photo_id,
                           h.hybrid_original_id,
                           h.hybrid_final_id,
                           h.hybrid_changed,
                           h.hybrid_margin,
                           c.score AS confidence
                    FROM public.hybrid_results AS h
                    LEFT JOIN public.dino_candidates AS c
                           ON c.run_id = h.dino_run_id AND c.rank = 1
                    WHERE h.status IN ({status_sql})
                    ORDER BY h.photo_id,
                             h.finished_at DESC NULLS LAST,
                             h.hybrid_run_id DESC
                ),
                amap AS MATERIALIZED (
                    SELECT af.fingerprint_id, min(af.address_id) AS address_id
                    FROM public.address_fingerprints AS af
                    JOIN public.fingerprints AS f
                      ON f.fingerprint_id = af.fingerprint_id AND f.active
                    JOIN public.address_directory AS d
                      ON d.address_id = af.address_id AND d.active
                    WHERE af.active
                    GROUP BY af.fingerprint_id
                )
                SELECT p.photo_id,
                       p.filename,
                       (
                           SELECT min(pr.plate_number)
                           FROM public.photo_regions AS pr
                           WHERE pr.photo_id = p.photo_id
                             AND pr.kind = 'billboard'
                             AND pr.plate_number IS NOT NULL
                       ) AS plate_number,
                       l.confidence,
                       l.hybrid_margin,
                       l.hybrid_changed,
                       lo.address_id AS original_address_id,
                       lf.address_id AS verdict_address_id,
                       ov.address_id AS override_address_id
                FROM public.photos AS p
                LEFT JOIN latest AS l ON l.photo_id = p.photo_id
                LEFT JOIN amap AS lo ON lo.fingerprint_id = l.hybrid_original_id
                LEFT JOIN amap AS lf ON lf.fingerprint_id = l.hybrid_final_id
                LEFT JOIN public.photo_address_overrides AS ov
                       ON ov.photo_id = p.photo_id
                ORDER BY p.photo_id
                """
            )
            result_rows = cur.fetchall()

            cur.execute(
                """
                SELECT af.address_id, COALESCE(sum(f.images_count), 0)::bigint
                FROM public.address_fingerprints AS af
                JOIN public.fingerprints AS f
                  ON f.fingerprint_id = af.fingerprint_id AND f.active
                WHERE af.active
                GROUP BY af.address_id
                """
            )
            fingerprint_photos = {
                int(address_id): int(count) for address_id, count in cur.fetchall()
            }

    rows: list[dict[str, Any]] = []

    for (
        photo_id,
        filename,
        plate_number,
        confidence,
        margin,
        changed,
        original_address_id,
        verdict_address_id,
        override_address_id,
    ) in result_rows:
        rows.append(
            {
                "photo_id": photo_id,
                "filename": filename or "",
                "plate_number": str(plate_number) if plate_number else None,
                "confidence": float(confidence) if confidence is not None else None,
                "margin": float(margin) if margin is not None else None,
                "changed": bool(changed),
                "original": int(original_address_id) if original_address_id is not None else None,
                "verdict": int(verdict_address_id) if verdict_address_id is not None else None,
                "override": int(override_address_id) if override_address_id is not None else None,
            }
        )

    return rows, fingerprint_photos


def verdict_state(
    row: dict[str, Any], *, low_score: float = 0.0, min_margin: float = 0.0
) -> str:
    """Доверенный вердикт, «Требуют проверки» или фото без вердикта."""

    if row.get("verdict") is None and row.get("confidence") is None:
        return "unprocessed"

    confidence = row.get("confidence")
    margin = row.get("margin")

    if low_score > 0 and confidence is not None and confidence < low_score:
        return "review"

    if min_margin > 0 and margin is not None and margin < min_margin:
        return "review"

    return "trusted"


def _recommend(
    *,
    address_id: int,
    fingerprint: int,
    labelled: int,
    accuracy: float | None,
    strict_accuracy: float | None,
    confusion: Counter,
    influence: Counter,
    review: int,
    overrides: int,
    canonical: dict[int, int],
    address_names: dict[int, str],
) -> list[dict[str, str]]:
    """Эвристики по каждому адресу."""

    result: list[dict[str, str]] = []

    def add(code: str, severity: str, text: str) -> None:
        result.append({"code": code, "severity": severity, "text": text})

    def short_name(address_id: int) -> str:
        """Короткое название адреса (simple_address), не числовой id."""

        name = str(address_names.get(address_id) or "").strip()

        return name or "адрес без названия"

    if labelled == 0:
        add(
            "no_labels",
            "info",
            "Нет подписанных кадров: процент совпадения вычислить нечем. "
            "Подпишите эталонные фото в имени файла.",
        )
    elif labelled < _MIN_LABELS_FOR_ACCURACY:
        add(
            "unstable_sample",
            "info",
            f"Мало подписанных кадров ({labelled}): процент нестабилен, "
            "оценку по адресу не следует делать.",
        )

    if fingerprint == 0:
        # Экран без слепка не может быть проверен даже при нуле подписей —
        # показываем это отдельно от «нет подписанных кадров».
        add(
            "no_fingerprint",
            "critical",
            "Нет активного слепка: распознать адрес нечем. Добавьте или "
            "активируйте слепок с эталонными кадрами.",
        )
    elif (
        0 < fingerprint
        and labelled >= _MIN_LABELS_FOR_FINGERPRINT
        and fingerprint < min(20, _SMALL_FINGERPRINT_RATIO * labelled)
    ):
        add(
            "small_fingerprint",
            "warning",
            f"Слепок мал ({fingerprint} фото) относительно подписанных "
            f"({labelled}): пополните слепок эталонными кадрами.",
        )

    if accuracy is not None and labelled >= _MIN_LABELS_FOR_ACCURACY:
        if accuracy < _CRITICAL_ACCURACY:
            add(
                "low_accuracy",
                "critical",
                f"Совпадение {accuracy:.0%} при {labelled} подписанных: "
                "проверьте слепок, подписи и алиасы адреса.",
            )
        elif accuracy < _LOW_ACCURACY:
            add(
                "low_accuracy",
                "warning",
                f"Совпадение {accuracy:.0%} при {labelled} подписанных: "
                "проверьте слепок и варианты названия адреса.",
            )

    if strict_accuracy is not None and accuracy is not None and strict_accuracy < accuracy - 0.02:
        add(
            "variant_mismatch",
            "info",
            "Часть фото совпала только после нормализации названий: "
            "сверьте варианты адреса в справочнике.",
        )

    if confusion:
        confused_id, count = confusion.most_common(1)[0]
        share = count / labelled if labelled else 0.0
        if count >= _DOMINANT_CONFUSION_COUNT and share >= _DOMINANT_CONFUSION_SHARE:
            add(
                "dominant_confusion",
                "warning",
                f"Часто путается с «{short_name(confused_id)}» "
                f"({share:.0%} подписанных): проверьте стороны A/B, "
                "пересечения улиц и похожие слепки.",
            )

    total_influence = sum(influence.values())

    if total_influence:
        neighbors_share = influence.get("neighbors", 0) / total_influence
        if neighbors_share >= _NEIGHBOR_DOMINANCE and (
            accuracy is None or accuracy < 0.90
        ):
            add(
                "neighbor_dominance",
                "warning",
                "Адрес в основном выбран соседями/серией: проверьте окно "
                "соседей и согласование серии.",
            )

        no_dino_share = influence.get("no_dino", 0) / total_influence
        if no_dino_share >= _NO_DINO_SHARE:
            add(
                "no_dino",
                "warning",
                "DINO часто не даёт ответа: слабый слепок или слишком "
                "высокий порог сходства.",
            )

    if labelled and review / labelled >= _REVIEW_SHARE:
        add(
            "review_share",
            "warning",
            f"Много кадров ушло в «Требуют проверки» ({review} из {labelled}): "
            "проверьте пороги low_score / min_margin.",
        )

    if overrides:
        add(
            "label_conflict",
            "info",
            f"Есть ручные исправления адреса ({overrides}): сверьте подписи "
            "файлов и справочник.",
        )

    if address_id in canonical:
        add(
            "duplicate_directory",
            "info",
            f"Дубль строки справочника: объединён с «{short_name(canonical[address_id])}».",
        )

    result.sort(key=lambda item: _SEVERITY_ORDER.get(item["severity"], 9))
    return result


def build_all_snapshot(
    rows: list[dict[str, Any]],
    *,
    address_names: dict[int, str],
    fingerprint_photos: dict[int, int],
    name_pairs: dict[int, tuple[str, str]] | None = None,
    canonical: dict[int, int] | None = None,
    excluded: set[int] | None = None,
    variants: dict[int, set[int]] | None = None,
    accepted_predictions: dict[int, set[int]] | None = None,
    screen_ids: set[int] | None = None,
    low_score: float = 0.0,
    min_margin: float = 0.0,
) -> dict[str, Any]:
    """
    Собрать сводку из строк `load_all_rows` (чистая функция, без БД).

    `canonical` — дубли справочника, `excluded` — адреса с ошибочной подписью,
    `variants` — допустимые варианты названия адреса, `screen_ids` — активные
    адреса экранов: если заданы, в таблице остаётся ровно по одной строке на
    экран, а неэкранные алиасы и варианты сворачиваются в него.
    """

    canonical = canonical or {}
    excluded = excluded or set()
    variants = variants or {}
    accepted_predictions = {
        int(expected): {int(value) for value in predicted}
        for expected, predicted in (accepted_predictions or {}).items()
    }
    screen_ids = (
        {int(value) for value in screen_ids} if screen_ids is not None else None
    )

    # Вариант названия — тот же физический адрес: в таблице он не должен
    # появляться отдельной строкой с нулём подписанных кадров. Связи в файле
    # исторически односторонние (B → A), поэтому здесь замыкаем их в группы:
    # «Вавилова 52» и «Вавилова ул. 52, B» совпадают в обе стороны.
    parent: dict[int, int] = {}

    def find(value: int) -> int:
        parent.setdefault(value, value)

        while parent[value] != value:
            parent[value] = parent[parent[value]]
            value = parent[value]

        return value

    def union(left: int, right: int) -> None:
        # Два разных активных экрана — не варианты названия одного адреса.
        # Иначе одна строка экрана исчезает из таблицы; такие связи в файле
        # вариантов считаем ошибкой данных и не применяем.
        if (
            screen_ids is not None
            and left in screen_ids
            and right in screen_ids
            and left != right
        ):
            return

        left_root, right_root = find(left), find(right)

        if left_root != right_root:
            # Представитель — минимальный «ключевой» id детерминированно.
            if left_root <= right_root:
                parent[right_root] = left_root
            else:
                parent[left_root] = right_root

    keys: set[int] = set()

    for target, accepted in variants.items():
        target_id = int(target)
        keys.add(target_id)

        for value in accepted:
            union(target_id, int(value))

    for key in keys:
        find(key)

    members: dict[int, set[int]] = defaultdict(set)

    for node in parent:
        members[find(node)].add(node)

    variant_owner: dict[int, int] = {}
    variant_group: dict[int, set[int]] = {}

    for root, nodes in members.items():
        # Экран — главный представитель группы: даже если ключом в файле
        # вариантов стоит неэкранный дубль (B-сторона, юридическое имя),
        # строка должна остаться на адресе экрана. Иначе таблица теряет
        # экран и показывает вместо него неэкранную строку.
        screen_nodes = nodes & screen_ids if screen_ids is not None else set()

        if screen_nodes:
            representative = min(screen_nodes)
        else:
            # Ключи файла — авторитетные представители; если их несколько,
            # берём минимальный, чтобы результат не зависел от порядка ключей.
            representative = min((nodes & keys) or nodes)

        for node in nodes:
            variant_owner[node] = representative
            variant_group[node] = set(nodes)

    name_pairs = name_pairs or {}

    def label_for(address_id: int | None) -> str:
        """
        Одна строка с сокращённым и полным названием адреса.

        У вариантов (A/B стороны, дубли справочника) показываем все названия
        через « = »: «Сельмаш 20 = Сельмаш пр-кт. 20 / Селиванова ул. 51, B*».
        """

        if address_id is None:
            return "без адреса"

        members = variant_group.get(address_id, {address_id})
        parts: list[str] = []

        for member in sorted(members):
            short, full = name_pairs.get(
                member, (address_names.get(member, ""), address_names.get(member, ""))
            )

            for value in (short, full):
                if value and value not in parts:
                    parts.append(value)

        return " = ".join(parts) or address_names.get(address_id, str(address_id))

    def canon(value: Any) -> int | None:
        if value is None:
            return None
        value = int(value)
        return canonical.get(value, value)

    assigned: Counter[int] = Counter()
    labelled: Counter[int] = Counter()
    correct: Counter[int] = Counter()
    strict_correct: Counter[int] = Counter()
    wrong: Counter[int] = Counter()
    review: Counter[int] = Counter()
    no_prediction: Counter[int] = Counter()
    confusion: dict[int, Counter] = defaultdict(Counter)
    influence: dict[int, Counter] = defaultdict(Counter)
    overrides: Counter[int] = Counter()
    total_review = 0
    total_no_prediction = 0
    total_plate_overrode_name = 0
    total_photos = 0

    for row in rows:
        raw_expected = canon(row.get("expected"))
        if screen_ids is not None and raw_expected is not None:
            expected_owner = variant_owner.get(raw_expected, raw_expected)
            if raw_expected not in screen_ids and expected_owner not in screen_ids:
                # Раздел «Качество» считает только видеоэкраны
                # (алиасы экрана сворачиваются в экран).
                continue

        state = verdict_state(
            row, low_score=low_score, min_margin=min_margin
        )
        predicted = canon(row.get("override"))

        if row.get("override") is not None:
            overrides[predicted] += 1
        elif state == "trusted":
            predicted = canon(row.get("verdict"))

        raw_predicted = predicted

        if predicted is not None:
            predicted = variant_owner.get(predicted, predicted)

        if screen_ids is not None and raw_expected is None:
            # Неподписанное фото учитываем только если оно распознано как экран.
            if predicted is None or predicted not in screen_ids:
                continue

        total_photos += 1

        # Распознанные фото считаем независимо от наличия подписи.
        if predicted is not None:
            assigned[predicted] += 1
            original = canon(row.get("original"))
            if original is None:
                influence[predicted]["no_dino"] += 1
            elif row.get("changed"):
                influence[predicted]["neighbors"] += 1
            else:
                influence[predicted]["dino"] += 1

        if raw_expected is None or raw_expected in excluded:
            continue

        expected = variant_owner.get(raw_expected, raw_expected)
        labelled[expected] += 1

        if predicted is None:
            if state == "review":
                review[expected] += 1
                total_review += 1
            else:
                no_prediction[expected] += 1
                total_no_prediction += 1
            continue

        accepted = set(variant_group.get(expected, {expected}))
        accepted.update(accepted_predictions.get(raw_expected, set()))

        # Номер таблички надёжнее подписи файла (владелец, 06.12.2026):
        # если они расходятся, случай считается верным, а не ошибкой.
        if row.get("plate_corrected"):
            correct[expected] += 1
            total_plate_overrode_name += 1
            continue

        if raw_predicted == raw_expected:
            strict_correct[expected] += 1
        if predicted in accepted:
            correct[expected] += 1
        else:
            wrong[expected] += 1
            confusion[expected][predicted] += 1

    fp_sizes: Counter[int] = Counter()

    for address_id, count in fingerprint_photos.items():
        address_id = canon(address_id)

        if address_id is not None:
            # Слепки вариантов тоже складываются в одну строку, иначе
            # дубли справочника остаются отдельной строкой с нулём фото.
            fp_sizes[variant_owner.get(address_id, address_id)] += int(count)

    addresses: list[dict[str, Any]] = []

    all_ids = set(assigned) | set(labelled) | set(fp_sizes)

    if screen_ids is not None:
        # В таблице — ровно по строке на активный экран. Экран без слепка,
        # подписей и распознанных фото тоже нужен: иначе он пропадает из
        # контроля, хотя адрес в справочнике есть.
        all_ids = (all_ids | screen_ids) & screen_ids

    for address_id in all_ids:
        total_labelled = labelled.get(address_id, 0)
        total_correct = correct.get(address_id, 0)
        top_confusion = [
            {
                "address_id": int(confused_id),
                "name": label_for(confused_id),
                "count": int(count),
                "pct_of_labelled": round(count / total_labelled, 4)
                if total_labelled
                else None,
                "pct_of_errors": round(count / wrong[address_id], 4)
                if wrong.get(address_id)
                else None,
            }
            for confused_id, count in confusion.get(address_id, Counter()).most_common(3)
        ]

        counts = influence.get(address_id) or Counter()
        top_kind = None
        top_share = None

        if counts:
            top_kind, top_count = counts.most_common(1)[0]
            top_share = round(top_count / sum(counts.values()), 3)

        accuracy = (
            round(total_correct / total_labelled, 4) if total_labelled else None
        )
        strict_accuracy = (
            round(strict_correct[address_id] / total_labelled, 4)
            if total_labelled
            else None
        )

        addresses.append(
            {
                "address_id": int(address_id),
                "name": label_for(address_id),
                "fingerprint_photos": int(fp_sizes.get(address_id, 0)),
                "photos": int(assigned.get(address_id, 0)),
                "labelled": total_labelled,
                "correct": total_correct,
                "wrong": int(wrong.get(address_id, 0)),
                "review": int(review.get(address_id, 0)),
                "no_prediction": int(no_prediction.get(address_id, 0)),
                "accuracy": accuracy,
                "strict_accuracy": strict_accuracy,
                "influence": (
                    {"kind": top_kind, "share": top_share, "counts": dict(counts)}
                    if top_kind
                    else None
                ),
                "confused_with": top_confusion,
                "overrides": int(overrides.get(address_id, 0)),
                "recommendations": _recommend(
                    address_id=address_id,
                    fingerprint=int(fp_sizes.get(address_id, 0)),
                    labelled=total_labelled,
                    accuracy=accuracy,
                    strict_accuracy=strict_accuracy,
                    confusion=confusion.get(address_id, Counter()),
                    influence=counts,
                    review=review.get(address_id, 0),
                    overrides=overrides.get(address_id, 0),
                    canonical=canonical,
                    address_names=address_names,
                ),
            }
        )

    addresses.sort(
        key=lambda item: (
            item["accuracy"] is None,
            -(item["accuracy"] or 0.0),
            -item["photos"],
            item["name"].casefold(),
        )
    )

    total_labelled = sum(labelled.values())
    total_correct = sum(correct.values())

    return {
        "totals": {
            "photos": total_photos,
            "labelled": total_labelled,
            "no_label": total_photos - total_labelled,
            "correct": total_correct,
            "wrong": sum(wrong.values()),
            "review": total_review,
            "no_prediction": total_no_prediction,
            "plate_overrode_name": total_plate_overrode_name,
            "accuracy": (
                round(total_correct / total_labelled, 4) if total_labelled else None
            ),
        },
        "settings": {
            "low_score": low_score,
            "min_margin": min_margin,
        },
        "addresses": addresses,
    }


def all_snapshot(mode: str = "current") -> dict[str, Any]:
    """Сводка за все периоды для вкладки «Качество»."""

    from app.hybrid import config as hybrid_config
    from app.api.recognition_quality_live import (
        AddressMatcher,
        _address_display_names,
    )
    from scripts import hybrid_weight_experiment as hwe
    from scripts.evaluate_sorting import load_addresses

    if mode not in {"current", "history"}:
        raise ValueError("mode must be 'current' or 'history'")

    # load_addresses() наполняет globals evaluate_sorting (алиасы, имена) —
    # вызываем его до первого AddressMatcher.match().
    addresses = load_addresses()
    matcher = AddressMatcher(addresses)
    # Второй проход по юридическим именам: короткое simple_address не всегда
    # совпадает с подписью файла (владелец, 28.11.2026).
    legal_matcher = AddressMatcher(_legal_addresses())

    rows, fingerprint_photos = load_all_rows(mode)

    # Номер таблички -> адреса справочника с этим номером (их может быть
    # несколько: две стороны одного щита).
    plate_owners: dict[str, set[int]] = defaultdict(set)

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT number, address_id FROM public.address_directory"
                " WHERE number IS NOT NULL AND btrim(number) <> ''"
            )
            for number, address_id in cur.fetchall():
                plate_owners[str(number)].add(int(address_id))

    # Один и тот же адрес в имени файла повторяется тысячи раз с разными
    # номерами копий: «Комарова 13 Космонавтов А (1..40).JPG». Кэшируем по
    # имени без хвостового номера, но НЕ по скелетону: скелетон склеивает
    # разные стили подписи («Нагибина 19 Б (1)» и «нагибина19_Б_001»), и
    # первый же неоднозначный ответ отравлял все остальные кадры: подписи
    # «Нагибина 19 Б» пропадали из подписанных. Иначе 44 тысячи вызовов
    # expected_address упираются в клиентский таймаут 30 с.
    expected_cache: dict[str, int | None] = {}

    for row in rows:
        filename = row.get("filename") or ""
        stem = re.sub(r"[\s_\-]*\(?\d{1,4}\)?$", "", Path(filename).stem)
        key = stem.casefold()
        cached = expected_cache.get(key, Ellipsis)

        if cached is not Ellipsis:
            expected = cached
        else:
            expected = matcher.match(filename) if filename else None

            if expected is None and filename:
                expected = legal_matcher.match(filename)

            expected_cache[key] = expected

        if expected is not None:
            expected = hwe.CANONICAL_ADDRESS.get(expected, expected)
            expected = hwe.LABEL_ADDRESS_CORRECTIONS.get(expected, expected)
        if expected in hwe.LABEL_ERROR_ADDRESSES:
            expected = None
        row["expected"] = expected

        # Номер таблички важнее подписи файла: имена бывают с опечатками.
        # Считаем «номер переопределил подпись» только когда итоговый адрес
        # действительно совпал с владельцем номера, а подпись — нет.
        # Иначе получался ложный плюс: номер указывал на другого владельца,
        # но итоговый адрес остался по подписи/гибриду.
        plate = row.get("plate_number")
        if expected is not None and plate:
            owners = {
                hwe.CANONICAL_ADDRESS.get(address_id, address_id)
                for address_id in plate_owners.get(str(plate), set())
            }
            if owners and expected not in owners:
                low_score = hybrid_config.low_score()
                min_margin = hybrid_config.min_margin()
                state = verdict_state(row, low_score=low_score, min_margin=min_margin)
                predicted_raw = row.get("override")
                if predicted_raw is None and state == "trusted":
                    predicted_raw = row.get("verdict")
                predicted = int(predicted_raw) if predicted_raw is not None else None
                if predicted is not None:
                    predicted = hwe.CANONICAL_ADDRESS.get(predicted, predicted)
                if predicted in owners:
                    row["plate_corrected"] = True

    name_pairs = _address_name_pairs()

    return build_all_snapshot(
        rows,
        address_names={
            address_id: short
            for address_id, (short, _full) in name_pairs.items()
        },
        name_pairs=name_pairs,
        fingerprint_photos=fingerprint_photos,
        canonical=hwe.CANONICAL_ADDRESS,
        excluded=hwe.LABEL_ERROR_ADDRESSES,
        variants=_load_variants(hwe.CANONICAL_ADDRESS),
        accepted_predictions=hwe.ACCEPTED_PREDICTIONS,
        screen_ids=_screen_address_ids(),
        low_score=hybrid_config.low_score(),
        min_margin=hybrid_config.min_margin(),
    )

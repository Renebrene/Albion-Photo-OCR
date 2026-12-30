"""
Жадное объединение одиночных серий по CLIP-похожести.

Одиночный кадр «Уточнению» не с чем сравнивать. Здесь для каждого ещё не
обработанного одиночного кадра ищутся самые похожие по CLIP кадры, их
описания/теги и клиент/бренд сравниваются, и совпадающие имена приводятся к
одному каноническому написанию. Кадр, попавший в сравнение (и запрос, и кандидат),
больше не участвует: жадный проход гарантирует, что одно фото не будет
втянуто в несколько разных объединений.

Тяжёлая часть — faiss-поиск — делается пакетами в параллельных CPU-потоках;
решения и запись в БД идут последовательно, чтобы исключения были детерминированы.

Исправления пишутся тремя местами, чтобы следующий прогон «Уточнения» их учёл:

- ``photo_qwen`` — через штатный ``apply_refined_values(reason='similar_unify')``
  (прошлая строка уходит в историю, ручные правки не трогаются);
- ``name_registry`` — новое каноническое имя с source='similar_unify';
- ``client_aliases`` — старое написание → каноническое (для правой панели).
"""

from __future__ import annotations

import argparse
import math
import os
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Iterable

from app.refine.description_candidates import text_similarity
from app.refine.logic import (
    DEFAULT_MAX_DISTANCE,
    build_groups,
    is_variant,
    registry_preferred,
    skeleton,
    strip_legal_form,
)

DEFAULT_THRESHOLD = 0.8
DEFAULT_TOP_K = 20
DEFAULT_BATCH = 256


def worker_count() -> int:
    raw = os.getenv("SCENE_UNIFY_WORKERS", "")
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    return max(1, (os.cpu_count() or 1) // 2)


def _tag_items(value: Any) -> list[str]:
    """Теги из JSONB (список/словарь) в список исходных строк."""

    if isinstance(value, dict):
        raw: Iterable[Any] = [item for sub in value.values() for item in _as_list(sub)]
    else:
        raw = _as_list(value)
    return [str(item).strip() for item in raw if str(item).strip()]


def _tag_set(value: Any) -> set[str]:
    """Нормализованное множество тегов (для сравнения)."""

    return {tag.lower() for tag in _tag_items(value)}


def _merged_tags(
    left_value: Any,
    right_value: Any,
    threshold: float,
    weights: dict[str, float] | None = None,
) -> list[str] | None:
    """
    Восстановить полный набор тегов макета по частично видимым копиям.

    Если один набор — подмножество другого (щит частично закрыт) или наборы
    почти совпадают, возвращаем объединение с сохранением исходного написания.
    """

    left, right = _tag_items(left_value), _tag_items(right_value)
    if not left and not right:
        return None
    if not left:
        return right
    if not right:
        return left

    left_keys, right_keys = _tag_set(left_value), _tag_set(right_value)
    if left_keys == right_keys:
        return None
    subset = left_keys < right_keys or right_keys < left_keys
    similarity = _jaccard(left_keys, right_keys, weights)
    if not (subset or _subset_evidence(left_keys, right_keys, weights)) and similarity + 1e-6 < threshold:
        return None

    # Сливаем по нормализованному ключу, оставляя более длинное написание.
    merged: dict[str, str] = {}
    for tag in left + right:
        key = tag.lower()
        if len(tag) > len(merged.get(key, "")):
            merged[key] = tag
    result = sorted(merged.values(), key=lambda tag: (-_weight(tag.lower(), weights), tag.lower()))
    return result


def _dominant_description(value: Any) -> str:
    """Главное описание кадра: все описания кропов склеены через « | »."""

    return str(value or "").split(" | ", 1)[0].strip()


def _with_dominant(value: Any, dominant: str) -> str:
    """Заменить главное описание, сохранив описания остальных кропов."""

    parts = str(value or "").split(" | ")
    if not parts or not parts[0].strip():
        return dominant
    parts[0] = dominant
    return " | ".join(parts)


def _merged_dominant(
    left_value: Any,
    right_value: Any,
    threshold: float,
    *,
    confirmed: bool = False,
) -> str | None:
    """
    Более полное главное описание: часть текста на закрытом щите
    восстанавливается по похожему кадру, где этот же текст виден целиком.
    """

    left, right = _dominant_description(left_value), _dominant_description(right_value)
    if not left and not right:
        return None
    if not left:
        return right
    if not right:
        return left

    if left.lower() in right.lower():
        return right
    if right.lower() in left.lower():
        return left
    if text_similarity(left, right) + 1e-6 >= threshold or confirmed:
        # Один и тот же макет уже подтверждён CLIP/тегами: более длинное
        # описание содержит текст, скрытый на другой копии щита.
        return left if len(left) >= len(right) else right
    return None


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return list(value)
    return [value]


_GENERIC_TAGS = {"рекламный щит", "щит", "реклама", "баннер", "текст", "логотип"}


def tag_weights(rows: Iterable[dict]) -> dict[str, float]:
    """
    Уникальность тега в корпусе: редкие теги важнее общих («рекламный щит»).

    Вес = обратная частота, нормированная на 0..1. Используется и как доказательство
    совпадения, и для порядка восстановленных тегов — сначала отличительные.
    """

    frequency: Counter[str] = Counter()
    documents = 0
    for row in rows:
        tags = _tag_set(row.get("tags"))
        if not tags:
            continue
        documents += 1
        frequency.update(tags)
    if not documents:
        return {}

    raw = {
        tag: math.log1p(documents / count) for tag, count in frequency.items()
    }
    top = max(raw.values()) or 1.0
    return {tag: round(value / top, 4) for tag, value in raw.items()}


def _weight(key: str, weights: dict[str, float] | None) -> float:
    if not weights:
        return 1.0
    return max(1e-6, weights.get(key, min(weights.values()) or 1e-6))


def _jaccard(
    left: set[str], right: set[str], weights: dict[str, float] | None = None
) -> float:
    if not left or not right:
        return 0.0
    union = left | right
    shared = sum(_weight(key, weights) for key in left & right)
    total = sum(_weight(key, weights) for key in union)
    return shared / total if total else 0.0


def _subset_evidence(
    left: set[str], right: set[str], weights: dict[str, float] | None = None
) -> bool:
    """Часть тегов макета видна на одном кадре, полный текст — на другом."""

    if not left or not right:
        return False
    small, large = (left, right) if left < right else (
        (right, left) if right < left else (set(), set())
    )
    if not small or len(large) <= len(small):
        return False
    distinctive = {tag for tag in small if tag not in _GENERIC_TAGS}
    if not distinctive:
        return False
    small_weight = sum(_weight(tag, weights) for tag in distinctive)
    new_weight = sum(_weight(tag, weights) for tag in large - small)
    # Достаточно одной отличительной детали: именно её и нет на закрытом кадре.
    return new_weight >= small_weight * 0.5


def evidence_score(
    left: dict,
    right: dict,
    weights: dict[str, float] | None = None,
) -> tuple[float, float, float]:
    """
    Три независимых признака совпадения: описание, теги, клиент/бренд.

    Возвращает (итог, описание, теги). Итог — максимум, потому что любой из
    признаков может подтвердить похожесть: длинное описание, точные теги или
    уже совпадающее имя.
    """

    description = text_similarity(
        _dominant_description(left.get("description")),
        _dominant_description(right.get("description")),
    )
    left_tags, right_tags = _tag_set(left.get("tags")), _tag_set(right.get("tags"))
    tags = _jaccard(left_tags, right_tags, weights)
    if _subset_evidence(left_tags, right_tags, weights):
        # Закрытый щит: часть текста видна, остальное восстанавливаем по паре.
        tags = max(tags, 0.8)

    names: list[float] = []
    for key in ("client", "brand"):
        a, b = strip_legal_form(left.get(key)), strip_legal_form(right.get(key))
        if a and b:
            names.append(text_similarity(a, b))
    name = max(names, default=0.0)

    return max(description, tags, name), description, tags


@dataclass
class Decision:
    changes: dict[str, dict[str, str]] = field(default_factory=dict)
    aliases: list[tuple[str, str, str]] = field(default_factory=list)
    registry: list[tuple[str, str]] = field(default_factory=list)
    evidence: float = 0.0
    clip_score: float = 0.0


def _compatible(left: str, right: str, threshold: float) -> bool:
    key_left, key_right = skeleton(left), skeleton(right)
    return bool(
        (key_left and key_left == key_right)
        or is_variant(left, right)
        or is_variant(right, left)
        or text_similarity(left, right) + 1e-6 >= threshold
    )


def unify_decision(
    seed_id: str,
    candidate_id: str,
    seed: dict,
    candidate: dict,
    clip_score: float,
    registries: dict[str, dict[str, str]] | None,
    *,
    threshold: float = DEFAULT_THRESHOLD,
    targets: dict[str, str] | None = None,
    weights: dict[str, float] | None = None,
) -> Decision | None:
    """
    Решение по паре кадров. Ничего не пишет — только возвращает исправления.

    Порог применяется и к CLIP-сходству, и к текстовым/теговым признакам.
    Если оба имени заполнены и явно разные, поле не трогается (спор), но
    второе поле пары всё равно может быть объединено.
    """

    if clip_score + 1e-6 < threshold:
        return None

    score, _description, _tags = evidence_score(seed, candidate, weights)
    if score + 1e-6 < threshold:
        return None

    changes: dict[str, dict[str, str]] = defaultdict(dict)
    aliases: list[tuple[str, str, str]] = []
    registry: list[tuple[str, str]] = []

    from app.refine.runner import _registry_for_field

    for field_name in ("client", "brand"):
        old_seed = strip_legal_form(seed.get(field_name))
        old_candidate = strip_legal_form(candidate.get(field_name))
        if not old_seed and not old_candidate:
            continue

        registry_field = _registry_for_field(registries, field_name) if registries else None

        if old_seed and old_candidate and not _compatible(old_seed, old_candidate, threshold):
            continue

        group_target = strip_legal_form((targets or {}).get(field_name or "") or "")
        if group_target:
            if old_seed and not _compatible(old_seed, group_target, threshold):
                continue
            if old_candidate and not _compatible(old_candidate, group_target, threshold):
                continue
            target = group_target
        elif old_seed and old_candidate:
            preferred = registry_preferred(old_seed, registry_field) or registry_preferred(
                old_candidate, registry_field
            )
            target = strip_legal_form(preferred) if preferred else (
                old_seed if len(old_seed) >= len(old_candidate) else old_candidate
            )
        else:
            target = old_seed or old_candidate
            preferred = registry_preferred(target, registry_field)
            if preferred:
                target = strip_legal_form(preferred)
        target = strip_legal_form(target)
        if not target:
            continue

        for photo_id, old in ((seed_id, old_seed), (candidate_id, old_candidate)):
            if old and old != target:
                aliases.append((old, target, field_name))
            if old != target:
                changes[photo_id][field_name] = target
        registry.append((field_name, target))

    # Теги и описание макета тоже восстанавливаем: если щит частично закрыт,
    # похожий кадр даёт недостающий текст. Эти же поля потом использует ранг
    # «Похожих» в app/clip/service.py — правка улучшает и поиск, и карточку.
    merged_tags = _merged_tags(
        seed.get("tags"), candidate.get("tags"), threshold, weights
    )
    if merged_tags is not None:
        for photo_id, row in ((seed_id, seed), (candidate_id, candidate)):
            if list(_tag_items(row.get("tags"))) != merged_tags:
                changes[photo_id]["tags"] = merged_tags

    merged_dominant = _merged_dominant(
        seed.get("description"),
        candidate.get("description"),
        threshold,
        confirmed=score + 1e-6 >= threshold,
    )
    if merged_dominant is not None:
        for photo_id, row in ((seed_id, seed), (candidate_id, candidate)):
            current = str(row.get("description") or "")
            updated = _with_dominant(current, merged_dominant)
            if updated != current:
                changes[photo_id]["description"] = updated

    if not changes:
        return None

    return Decision(
        changes=dict(changes),
        aliases=aliases,
        registry=registry,
        evidence=round(score, 4),
        clip_score=round(clip_score, 4),
    )


def greedy_assign(
    order: list[str],
    neighbors: dict[str, dict[str, float]],
    rows: dict[str, dict],
    registries: dict[str, dict[str, str]] | None,
    *,
    threshold: float = DEFAULT_THRESHOLD,
    weights: dict[str, float] | None = None,
) -> dict:
    """
    Жадный проход: каждый кадр и все его кандидаты после этого удаляются из пула.

    `neighbors` — {photo_id: {другой_id: clip_score}} уже отфильтрованный по
    порогу. Возвращает накопленные исправления и счётчики.
    """

    working = {photo_id: dict(row) for photo_id, row in rows.items()}
    processed: set[str] = set()
    changes: dict[str, dict[str, str]] = defaultdict(dict)
    aliases: set[tuple[str, str, str]] = set()
    registry: set[tuple[str, str]] = set()
    decisions = 0
    samples: list[dict] = []

    for seed_id in order:
        if seed_id in processed or seed_id not in working:
            continue
        candidates = [
            (photo_id, score)
            for photo_id, score in (neighbors.get(seed_id) or {}).items()
            if photo_id != seed_id and photo_id not in processed and photo_id in working
        ]
        processed.add(seed_id)
        processed.update(photo_id for photo_id, _score in candidates)

        # Один канонический вариант на всю группу: иначе «a» → «ab» → «abc»
        # оставлял бы промежуточное написание у уже обработанного кандидата.
        from app.refine.runner import _registry_for_field

        group_targets: dict[str, str] = {}
        for field_name in ("client", "brand"):
            values = [
                strip_legal_form(working[photo_id].get(field_name))
                for photo_id in [seed_id] + [pid for pid, _score in candidates]
            ]
            values = [value for value in values if value]
            if not values:
                continue
            registry_field = _registry_for_field(registries, field_name) if registries else None
            preferred = next(
                (
                    found
                    for value in values
                    if (found := registry_preferred(value, registry_field))
                ),
                None,
            )
            group_targets[field_name] = strip_legal_form(preferred) or max(
                values, key=len
            )

        for candidate_id, score in sorted(candidates, key=lambda item: -item[1]):
            decision = unify_decision(
                seed_id,
                candidate_id,
                working[seed_id],
                working[candidate_id],
                score,
                registries,
                threshold=threshold,
                targets=group_targets,
                weights=weights,
            )
            if decision is None:
                continue
            decisions += 1
            if len(samples) < 20:
                samples.append(
                    {
                        "seed": seed_id,
                        "candidate": candidate_id,
                        "clip": decision.clip_score,
                        "evidence": decision.evidence,
                        "before": {
                            field_name: working[photo_id].get(field_name)
                            for photo_id in (seed_id, candidate_id)
                            for field_name in decision.changes.get(photo_id, {})
                        },
                        "changes": decision.changes,
                    }
                )
            for photo_id, fields in decision.changes.items():
                changes[photo_id].update(fields)
                working[photo_id].update(fields)
            aliases.update(decision.aliases)
            registry.update(decision.registry)

    return {
        "changes": dict(changes),
        "aliases": sorted(aliases),
        "registry": sorted(registry),
        "decisions": decisions,
        "processed": len(processed),
        "seeds": len(order),
        "samples": samples,
    }


def singleton_frames(frames: list, *, gap_seconds: float = 30.0) -> list:
    """Только кадры, у которых в серии нет соседей (по правилам «Уточнения»)."""

    from app.refine import config as refine_config

    groups = build_groups(
        frames,
        gap_seconds=refine_config.gap_seconds(),
        max_distance=DEFAULT_MAX_DISTANCE,
    )
    seen: set[str] = set()
    result = []
    for group in groups:
        if len(group) != 1:
            continue
        frame = group[0]
        if frame.photo_id in seen:
            continue
        seen.add(frame.photo_id)
        result.append(frame)
    return result


def iter_singleton_frames(limit: int = 0) -> Iterable:
    """Все одиночные кадры корпуса, страницами по экранам.

    `limit` — всего кадров за прогон; 0 означает весь корпус.
    """

    from app.refine import runner

    screens = runner.list_screens()
    page_size = max(1, limit) if limit > 0 else 20000
    loaded = 0
    for batch in runner._screen_batches(screens, page_size):
        page = runner.load_frames(page_size, screens=batch)
        for frame in singleton_frames(page):
            yield frame
        loaded += len(page)
        if limit > 0 and loaded >= limit:
            break


def load_qwen_rows(photo_ids: Iterable[str]) -> dict[str, dict]:
    """Строки QWEN для кандидатов; ручные правки не участвуют в объединении."""

    from app.ingest.database import get_connection

    ids = list(dict.fromkeys(str(photo_id) for photo_id in photo_ids))
    if not ids:
        return {}
    rows: dict[str, dict] = {}
    with get_connection() as conn:
        with conn.cursor() as cur:
            for start in range(0, len(ids), 4000):
                chunk = ids[start : start + 4000]
                cur.execute(
                    """
                    SELECT photo_id, description, tags, client, brand, qwen_model
                    FROM public.photo_qwen
                    WHERE photo_id = ANY(%s)
                      AND status = 'DONE'
                      AND COALESCE(qwen_model, '') <> 'manual-edit'
                    """,
                    (chunk,),
                )
                for photo_id, description, tags, client, brand, model in cur.fetchall():
                    rows[str(photo_id)] = {
                        "description": description,
                        "tags": tags,
                        "client": client,
                        "brand": brand,
                        "qwen_model": model,
                    }
    return rows


def load_clip_state():
    """Индекс и векторы CLIP; итог — (index, rows, vectors, positions)."""

    from app.clip import service as clip

    clip._absorb_pending()
    clip._state.ensure()
    index = clip._state.index
    vectors = index.reconstruct_n(0, index.ntotal)
    return index, clip._state.rows, vectors, clip._state.by_photo_positions


def search_neighbors(
    seed_ids: list[str],
    *,
    index,
    vectors,
    rows: list[dict],
    by_photo_positions: dict[str, list[int]],
    allowed: set[str],
    top_k: int = DEFAULT_TOP_K,
    threshold: float = DEFAULT_THRESHOLD,
    workers: int | None = None,
) -> dict[str, dict[str, float]]:
    """Пакетный faiss-поиск по CPU в параллельных потоках."""

    import faiss
    import numpy as np

    # Параллелим пакеты на уровне Python: faiss внутри одного вызова тогда
    # не размножает OpenMP-потоки и не переподписывает CPU.
    faiss.omp_set_num_threads(1)

    positions: list[tuple[str, int]] = []
    for seed_id in seed_ids:
        hits = by_photo_positions.get(str(seed_id)) or []
        if hits:
            positions.append((str(seed_id), int(hits[0])))
    if not positions:
        return {}

    queries = [vectors[position] for _seed, position in positions]
    batches = [
        (positions[start : start + DEFAULT_BATCH], queries[start : start + DEFAULT_BATCH])
        for start in range(0, len(positions), DEFAULT_BATCH)
    ]

    def _one_batch(batch):
        batch_positions, batch_queries = batch
        scores, hits = index.search(
            np.asarray(batch_queries, dtype="float32"), top_k
        )
        found: dict[str, dict[str, float]] = {}
        for (seed_id, _position), row_scores, row_hits in zip(
            batch_positions, scores, hits
        ):
            best: dict[str, float] = {}
            for score, hit in zip(row_scores.tolist(), row_hits.tolist()):
                if hit < 0 or hit >= len(rows):
                    continue
                if float(score) + 1e-6 < threshold:
                    break
                photo_id = str(rows[int(hit)].get("photo_id") or "")
                if (
                    not photo_id
                    or photo_id == seed_id
                    or photo_id not in allowed
                    or best.get(photo_id, -1) >= float(score)
                ):
                    continue
                best[photo_id] = float(score)
            if best:
                found[seed_id] = best
        return found

    result: dict[str, dict[str, float]] = {}
    with ThreadPoolExecutor(max_workers=workers or worker_count()) as pool:
        for found in pool.map(_one_batch, batches):
            result.update(found)
    return result


def upsert_name(conn, *, kind: str, name: str, source: str, source_path: str) -> bool:
    """Каноническое имя в реестре (тот же конфликт, что у MEGA-импорта)."""

    norm = skeleton(name)
    if not norm:
        return False
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO name_registry (kind, name, name_norm, source, source_path, confidence, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
            ON CONFLICT (kind, name_norm) DO UPDATE SET
                name = CASE
                    WHEN length(EXCLUDED.name) >= length(name_registry.name) THEN EXCLUDED.name
                    ELSE name_registry.name
                END,
                source = EXCLUDED.source,
                source_path = COALESCE(EXCLUDED.source_path, name_registry.source_path),
                confidence = COALESCE(EXCLUDED.confidence, name_registry.confidence),
                updated_at = CURRENT_TIMESTAMP
            """,
            (kind, name, norm, source, source_path, 0.8),
        )
    return True


def persist(result: dict) -> dict:
    """Записать исправления в photo_qwen / name_registry / client_aliases."""

    from app.api import repository
    from app.ingest.database import get_connection
    from app.qwen import database as qwen_db
    from app.refine.runner import load_name_registry

    applied_photos = 0
    for photo_id, values in result["changes"].items():
        if qwen_db.apply_refined_values(photo_id, values, reason="similar_unify"):
            applied_photos += 1

    aliases = 0
    for alias, canonical, kind in result["aliases"]:
        repository.upsert_client_alias(
            alias, canonical, kind=kind, actor="similar_unify"
        )
        aliases += 1

    registry = 0
    registries = load_name_registry()
    with get_connection() as conn:
        for kind, name in result["registry"]:
            if name in (registries.get(kind) or {}).values():
                continue
            if upsert_name(
                conn,
                kind=kind,
                name=name,
                source="similar_unify",
                source_path="greedy_singleton_clip",
            ):
                registry += 1

    return {"photos": applied_photos, "aliases": aliases, "registry": registry}


def run(*, limit: int = 0, threshold: float = DEFAULT_THRESHOLD, top_k: int = DEFAULT_TOP_K, workers: int | None = None, apply: bool = False) -> dict:
    from app.refine.runner import load_name_registry

    frames = list(iter_singleton_frames(limit))
    ids = [frame.photo_id for frame in frames]
    rows = load_qwen_rows(ids)
    index, meta_rows, vectors, by_photo_positions = load_clip_state()
    neighbors = search_neighbors(
        ids,
        index=index,
        vectors=vectors,
        rows=meta_rows,
        by_photo_positions=by_photo_positions,
        allowed=set(rows),
        top_k=top_k,
        threshold=threshold,
        workers=workers,
    )
    weights = tag_weights(rows.values())
    result = greedy_assign(
        ids,
        neighbors,
        rows,
        load_name_registry(),
        threshold=threshold,
        weights=weights,
    )
    summary = {
        "singletons": len(ids),
        "with_qwen": len(rows),
        "neighbors": len(neighbors),
        "processed": result["processed"],
        "decisions": result["decisions"],
        "photos_changed": len(result["changes"]),
        "aliases": len(result["aliases"]),
        "registry": len(result["registry"]),
        "samples": result["samples"],
    }
    if apply and result["changes"]:
        summary["written"] = persist(result)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Записать исправления (по умолчанию только расчёт)")
    parser.add_argument("--dry-run", action="store_true", help="Только расчёт (поведение по умолчанию)")
    parser.add_argument("--limit", type=int, default=0, help="Максимум кадров за прогон (0 = все)")
    parser.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    parser.add_argument("--top-k", type=int, default=DEFAULT_TOP_K)
    parser.add_argument("--workers", type=int, default=0)
    args = parser.parse_args()

    import json

    summary = run(
        limit=args.limit,
        threshold=args.threshold,
        top_k=args.top_k,
        workers=args.workers or None,
        apply=args.apply,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

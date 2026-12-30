"""Схлопывание вариантов клиент/бренд по справочнику канонических имён.

Умный поиск: для каждого сырого значения QWEN ищем ближайшее каноническое
имя в ``name_registry`` (точка входа — skeleton + edit-distance). Найденное
сохранение уходит в ``client_aliases``, поэтому правая панель, фильтры и
будущее «Уточнение» видят одно имя вместо «Сбер/Сбербанк» или
«щаурма от души/Шаурма от души».

По умолчанию dry-run. Применение: ``--apply``.
"""

from __future__ import annotations

import argparse
from collections import defaultdict

from app.api.repository import upsert_client_alias
from app.ingest.database import get_connection
from app.refine.description_candidates import text_similarity
from app.refine.logic import skeleton

MIN_VARIANT_SCORE = 0.9
MIN_REPAIR_SCORE = 0.95
ACTOR = "variant_fold"


def _registry() -> dict[str, list[str]]:
    buckets: dict[str, list[str]] = defaultdict(list)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT kind, name FROM public.name_registry
                WHERE name IS NOT NULL AND btrim(name) <> ''
                """
            )
            for kind, name in cur.fetchall():
                buckets[str(kind)].append(str(name).strip())
    return buckets


def _raw_values() -> list[tuple[str, str]]:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT DISTINCT 'client' AS kind, client AS value
                FROM public.photo_qwen
                WHERE status = 'DONE' AND client IS NOT NULL AND btrim(client) <> ''
                UNION
                SELECT DISTINCT 'brand', brand
                FROM public.photo_qwen
                WHERE status = 'DONE' AND brand IS NOT NULL AND btrim(brand) <> ''
                ORDER BY 1, 2
                """
            )
            return [(str(k), str(v).strip()) for k, v in cur.fetchall()]


def _known_aliases() -> set[tuple[str, str]]:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT kind, alias FROM public.client_aliases")
            return {(str(k), str(a).strip().lower()) for k, a in cur.fetchall()}


def _rank(candidate: str) -> tuple[int, int]:
    """При равном skeleton предпочитаем полное имя не ЗАГЛАВНЫМИ буквами."""

    return (len(candidate), 0 if candidate.isupper() else 1)


def best_canonical(value: str, candidates: list[str]) -> tuple[str, float] | None:
    """Лучшее каноническое имя по skeleton/префиксу/edit-distance."""

    key = skeleton(value)
    if not key:
        return None

    best: tuple[str, float] | None = None
    for candidate in candidates:
        candidate_key = skeleton(candidate)
        if not candidate_key or candidate.lower() == value.lower():
            continue

        score = 0.0
        if candidate_key == key:
            # Один и тот же skeleton: выбираем полное написание (_rank).
            score = 1.0
        else:
            # Только опечатки/почти точные совпадения. Префиксные «дополнения»
            # («Сбер» → «Сбербанк», «Помидор» → «ПОМИДОРКА») слишком часто
            # склеивают разные бренды — их чиним точечно, не массово.
            score = text_similarity(value, candidate)

        if score < MIN_VARIANT_SCORE:
            continue
        current = (score, _rank(candidate))
        if best is None or current > (best[1], _rank(best[0])):
            best = (candidate, round(score, 3))

    return best


def repair_aliases() -> list[tuple[str, str, str, str, float]]:
    """Перевести существующие алиасы на лучшие канонические имена."""

    registry = _registry()
    repairs: list[tuple[str, str, str, str, float]] = []
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT kind, alias, canonical FROM public.client_aliases")
            rows = cur.fetchall()

    for kind, alias, canonical in rows:
        kind, alias, canonical = str(kind), str(alias).strip(), str(canonical).strip()
        best = best_canonical(alias, registry.get(kind, []) + registry.get("unknown", []))
        if best is None or best[0] == canonical or best[1] < MIN_REPAIR_SCORE:
            continue
        # Не склеиваем разные имена по общему префиксу: только тот же skeleton
        # (регистр/пунктуация) или почти точная опечатка.
        same_key = skeleton(alias) == skeleton(best[0])
        if not same_key and abs(len(skeleton(alias)) - len(skeleton(best[0]))) > 2:
            continue
        if _rank(best[0]) <= _rank(canonical):
            continue
        repairs.append((kind, alias, canonical, best[0], best[1]))

    return repairs


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="Записать алиасы в БД")
    parser.add_argument(
        "--repair-aliases",
        action="store_true",
        help="Перевести существующие алиасы на лучшие канонические имена",
    )
    parser.add_argument("--limit", type=int, default=0, help="Не больше пар (0 = все)")
    args = parser.parse_args()

    if args.repair_aliases:
        repairs = repair_aliases()
        print(f"алиасов для исправления: {len(repairs)}")
        for kind, alias, old, new, score in repairs[:30]:
            print(f"  {kind}: {alias!r}: {old!r} → {new!r} ({score})")
        if args.apply:
            for kind, alias, _old, new, _score in repairs:
                upsert_client_alias(
                    alias, new, kind=kind, actor="variant_fold_repair"
                )
            print(f"исправлено алиасов: {len(repairs)}")
        return 0

    registry = _registry()
    known = _known_aliases()
    found: list[tuple[str, str, str, float]] = []

    for kind, value in _raw_values():
        if (kind, value.lower()) in known:
            continue
        candidates = registry.get(kind, []) + registry.get("unknown", [])
        best = best_canonical(value, candidates)
        if best is not None:
            found.append((kind, value, best[0], best[1]))

    found.sort(key=lambda row: (-row[3], row[0], row[1]))
    if args.limit:
        found = found[: args.limit]

    print(f"найдено вариантов: {len(found)}")
    for kind, value, canonical, score in found[:20]:
        print(f"  {kind}: {value!r} → {canonical!r} ({score})")

    if args.apply:
        saved = 0
        for kind, value, canonical, _score in found:
            upsert_client_alias(value, canonical, kind=kind, actor=ACTOR)
            saved += 1
        print(f"сохранено алиасов: {saved}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

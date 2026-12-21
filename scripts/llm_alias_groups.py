#!/usr/bin/env python
"""
Свести похожие названия клиентов/брендов в справочник алиасов с помощью LLM.

Кандидаты ищутся локально (нормализация + difflib по блокам первого слова),
решение «это написания одного рекламодателя?» принимает локальная Qwen строгим
JSON. Без --apply ничего не пишется: только печатается разбор групп. С --apply
создаются алиасы в client_aliases (журнал правок: actor='llm').

Примеры:
    python scripts/llm_alias_groups.py
    python scripts/llm_alias_groups.py --apply
    python scripts/llm_alias_groups.py --threshold 0.85 --limit-groups 20
"""

from __future__ import annotations

import argparse
import json
import re
from difflib import SequenceMatcher

from app.api import repository
from app.qwen.processor import chat_text

STOP_TOKENS = frozenset(
    {"и", "а", "но", "или", "and", "or", "the", "a", "an", "of"}
)

PROMPT = (
    "Ты нормализуешь названия рекламодателей в базе фотографий вывесок. "
    "Каждая группа ниже — просто похожие строки; разбей её на подгруппы, "
    "которые точно относятся к одному рекламодателю. Учитывай регистр, "
    "пунктуацию, опечатки, сокращения и порядок слов, но НЕ склеивай разные "
    "компании (например, «Союз машиностроителей России» и «Союз "
    "машиностроения России» могут быть разными). Шумные строки оставь вне "
    "подгрупп. "
    "Ответь СТРОГИМ JSON без пояснений: "
    '{{"groups": [{{"id": 1, "subgroups": [{{"canonical": '
    '"самое полное корректное название", "variants": ["строка", "строка"]}}]}}]}}. '
    "canonical выбирай из строк подгруппы или исправь очевидную опечатку. "
    "Подгруппа из одной строки не нужна.\n\n"
    "Группы:\n{groups}"
)


def name_key(value: str) -> str:
    """Нормализованный ключ названия (как в подсказках фронтенда)."""

    text = str(value or "").lower().replace("ё", "е")
    tokens = re.findall(r"[a-zа-я0-9]+", text)
    meaningful = [
        token
        for token in tokens
        if token not in STOP_TOKENS and (len(token) > 1 or token.isdigit())
    ]

    return " ".join(meaningful) or " ".join(tokens)


def block_key(value: str) -> str:
    """Блок сравнения: первые символы первого значимого слова."""

    key = name_key(value)

    return key.split(" ")[0][:4] if key else ""


def candidate_clusters(
    entries: list[dict], *, threshold: float = 0.82
) -> list[list[dict]]:
    """
    Сгруппировать похожие названия.

    ``entries``: ``[{"name", "kind", "count"}]``. Точные повторы склеиваются,
    похожие сравниваются только внутри блока первого слова (иначе O(n²) по
    всей базе). Возвращает группы из 2+ разных написаний.
    """

    by_name: dict[str, dict] = {}

    for entry in entries:
        name = str(entry.get("name") or "").strip()

        if not name:
            continue

        item = by_name.setdefault(
            name, {"name": name, "kinds": set(), "count": 0}
        )
        item["kinds"].add(str(entry.get("kind") or "client"))
        item["count"] += int(entry.get("count") or 0)

    names = sorted(by_name.values(), key=lambda item: -item["count"])
    parent = list(range(len(names)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]

        return index

    def union(left: int, right: int) -> None:
        root_left, root_right = find(left), find(right)

        if root_left != root_right:
            parent[root_right] = root_left

    blocks: dict[str, list[int]] = {}

    for index, item in enumerate(names):
        blocks.setdefault(block_key(item["name"]), []).append(index)

    for indexes in blocks.values():
        for left_pos, left in enumerate(indexes):
            for right in indexes[left_pos + 1:]:
                ratio = SequenceMatcher(
                    None,
                    name_key(names[left]["name"]),
                    name_key(names[right]["name"]),
                ).ratio()

                if ratio >= threshold:
                    union(left, right)

    groups: dict[int, list[dict]] = {}

    for index, item in enumerate(names):
        groups.setdefault(find(index), []).append(item)

    return [group for group in groups.values() if len(group) > 1]


def parse_subgroups(
    data: object, chunk: list[list[dict]]
) -> list[tuple[list[dict], str]]:
    """[ (варианты, canonical) ] из строгого JSON модели."""

    groups = data.get("groups") if isinstance(data, dict) else None
    answers = {
        int(entry.get("id")): entry
        for entry in groups or []
        if isinstance(entry, dict) and str(entry.get("id", "")).isdigit()
    }
    result: list[tuple[list[dict], str]] = []

    for number, cluster in enumerate(chunk, start=1):
        entry = answers.get(number) or {}
        # «Купер», «КУПЕР» и «купер» имеют один ключ, поэтому их нельзя
        # хранить по одному: иначе позднее написание перетирало раннее.
        by_lower: dict[str, list[dict]] = {}

        for item in cluster:
            by_lower.setdefault(item["name"].strip().lower(), []).append(item)

        for subgroup in entry.get("subgroups") or []:
            if not isinstance(subgroup, dict):
                continue

            canonical = str(subgroup.get("canonical") or "").strip()
            items: list[dict] = []

            def add(item):
                if item is not None and item not in items:
                    items.append(item)

            for variant in subgroup.get("variants") or []:
                for item in by_lower.get(str(variant).strip().lower(), []):
                    add(item)

            # Само каноническое написание обязано быть в группе: иначе
            # самая частая строка останется без алиаса и не склеится.
            canonical_items = by_lower.get(canonical.lower()) or []

            if canonical_items:
                canonical_item = canonical_items[0]

                if canonical_item in items:
                    items.remove(canonical_item)

                items.insert(0, canonical_item)

            # Модель предлагает, код проверяет: строки, слишком далёкие от
            # canonical, не берём (шум вроде «Купед» рядом с «Купер»).
            target_key = name_key(canonical)
            items = [
                item
                for item in items
                if SequenceMatcher(
                    None, name_key(item["name"]), target_key
                ).ratio() >= 0.85
            ]

            if len(items) > 1 and canonical:
                result.append((items, canonical))

    return result


def ask_groups(
    clusters: list[list[dict]], *, batch_size: int = 6
) -> list[tuple[list[dict], str]]:
    """Подтвердить подгруппы моделью: [(варианты, canonical)]."""

    from app.api.nl_search import _extract_json

    decisions: list[tuple[list[dict], str]] = []

    for start in range(0, len(clusters), batch_size):
        chunk = clusters[start:start + batch_size]
        lines = []

        for number, cluster in enumerate(chunk, start=1):
            variants = [
                item["name"]
                for item in sorted(cluster, key=lambda item: -item["count"])[:8]
            ]
            lines.append(f"{number}: {json.dumps(variants, ensure_ascii=False)}")

        try:
            content = chat_text(PROMPT.format(groups="\n".join(lines)))
            data = _extract_json(content)
        except Exception:  # noqa: BLE001 - модель может ответить мусором
            continue

        decisions.extend(parse_subgroups(data, chunk))

    return decisions


def apply_decision(
    cluster: list[dict],
    canonical: str,
    aliases: dict[str, str],
    *,
    force: bool = False,
) -> list[tuple[str, str, str]]:
    """
    Записать алиасы вариантов на *canonical*.

    Существующие сопоставления не перетираются без ``force``: решение
    владельца важнее ИИ. Возвращает ``[(kind, alias, canonical)]``.
    """

    written: list[tuple[str, str, str]] = []
    target = canonical.strip().lower()

    for item in cluster:
        name = item["name"]

        if name.strip().lower() == target:
            continue

        existing = aliases.get(name.strip().lower())

        if existing and existing.strip().lower() != target and not force:
            continue

        for kind in sorted(item["kinds"]):
            repository.upsert_client_alias(
                name, canonical, kind=kind, actor="llm"
            )
            written.append((kind, name, canonical))

    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="записать алиасы")
    parser.add_argument(
        "--force",
        action="store_true",
        help="перетирать существующие алиасы решением ИИ",
    )
    parser.add_argument("--threshold", type=float, default=0.82)
    parser.add_argument("--limit-groups", type=int, default=0)
    parser.add_argument("--batch-size", type=int, default=6)
    args = parser.parse_args(argv)

    entries = repository.list_qwen_client_names()
    clusters = candidate_clusters(entries, threshold=args.threshold)
    total = len(clusters)

    if args.limit_groups:
        clusters = clusters[: args.limit_groups]

    suffix = f", обрабатываю {len(clusters)}" if len(clusters) != total else ""
    print(f"названий: {len(entries)}, групп-кандидатов: {total}{suffix}")

    aliases = repository.client_alias_map() if args.apply else {}
    written = 0
    confirmed = 0

    for cluster, canonical in ask_groups(clusters, batch_size=args.batch_size):
        names = ", ".join(
            f"{item['name']} ({item['count']})"
            for item in sorted(cluster, key=lambda item: -item["count"])
        )

        confirmed += 1
        print(f"[группа] {canonical} <- {names}")

        if args.apply:
            for kind, alias, target in apply_decision(
                cluster, canonical, aliases, force=args.force
            ):
                written += 1
                print(f"   + {kind}: {alias} -> {target}")

    print(f"подтверждено групп: {confirmed}, записано алиасов: {written}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python
"""
Подбор порога сходства CLIP для «Похожих» по QWEN-описаниям.

Сэмплирует запросные кропы, берёт ближайшие кропы из индекса CLIP и
сравнивает QWEN-поля пар (клиент/бренд/категория/описание) по корзинам
косинусной близости: где ещё совпадает реклама, а где начинается шум.

Использование:
  .venv/bin/python scripts/experiment_similar_threshold.py [--queries 800] [--top 40]
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app.ingest.database import get_connection  # noqa: E402

BINS = [
    (0.0, 0.5),
    (0.5, 0.6),
    (0.6, 0.65),
    (0.65, 0.7),
    (0.7, 0.75),
    (0.75, 0.8),
    (0.8, 0.85),
    (0.85, 0.9),
    (0.9, 0.95),
    (0.95, 1.01),
]

WORD_RE = re.compile(r"[a-zа-яё0-9]+", re.IGNORECASE)


def norm_name(value: object) -> str:
    return "".join(ch for ch in str(value or "").casefold() if ch.isalnum())


def desc_tokens(text: str) -> set[str]:
    out = set()
    for word in WORD_RE.findall(str(text or "").lower()):
        if len(word) >= 3:
            out.add(word[:6])
    return out


def jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def bin_index(score: float) -> int:
    for i, (lo, hi) in enumerate(BINS):
        if lo <= score < hi:
            return i
    return len(BINS) - 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--queries", type=int, default=800)
    parser.add_argument("--top", type=int, default=40)
    args = parser.parse_args()

    clip_dir = REPO_ROOT / "data" / "clip"
    meta_path = clip_dir / "clip_meta.jsonl"
    emb_path = clip_dir / "clip_embeddings.npy"
    if not meta_path.is_file() or not emb_path.is_file():
        raise SystemExit("нет data/clip/clip_meta.jsonl / clip_embeddings.npy")

    meta = [json.loads(line) for line in meta_path.open(encoding="utf-8")]
    emb = np.load(emb_path).astype("float32")
    assert len(meta) == len(emb), (len(meta), len(emb))
    norms = np.linalg.norm(emb, axis=1, keepdims=True)
    emb = emb / np.maximum(norms, 1e-8)

    region_ids = [int(row["region_id"]) for row in meta]
    photo_ids = [str(row["photo_id"]) for row in meta]

    qwen: dict[int, dict] = {}
    with get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT r.region_id,
                   COALESCE(NULLIF(btrim(r.qwen_fields->>'client'), ''), q.client),
                   COALESCE(NULLIF(btrim(r.qwen_fields->>'brand'), ''), q.brand),
                   COALESCE(NULLIF(btrim(r.qwen_fields->>'category'), ''), q.category),
                   COALESCE(NULLIF(btrim(r.qwen_fields->>'description'), ''), q.description)
            FROM public.photo_regions AS r
            LEFT JOIN public.photo_qwen AS q ON q.photo_id = r.photo_id
            WHERE r.kind = 'billboard'
            """
        )
        for rid, client, brand, category, description in cur.fetchall():
            qwen[int(rid)] = {
                "client": client or "",
                "brand": brand or "",
                "category": category or "",
                "description": description or "",
                "tokens": desc_tokens(description or ""),
            }

    rnd = random.Random(20261218)
    candidates = [
        i for i, rid in enumerate(region_ids)
        if qwen.get(rid, {}).get("description")
    ]
    rnd.shuffle(candidates)
    query_idx = candidates[: args.queries]

    # Быстрый точный поиск через FAISS (тот же IndexFlatIP, что в сервисе).
    import faiss

    index = faiss.IndexFlatIP(emb.shape[1])
    index.add(emb)

    bin_stats = defaultdict(Counter)
    mismatch_examples = defaultdict(list)
    per_query_counts = {t: [] for t in (0.65, 0.7, 0.75, 0.8, 0.85)}

    for qi in query_idx:
        qrid = region_ids[qi]
        qphoto = photo_ids[qi]
        q = qwen.get(qrid)
        if not q or not q["description"]:
            continue
        scores, hits = index.search(emb[qi : qi + 1], args.top + 8)
        kept = 0
        for score, pos in zip(scores[0].tolist(), hits[0].tolist()):
            if pos == qi:
                continue
            if photo_ids[pos] == qphoto:
                continue
            kept += 1
            if kept > args.top:
                break
            rid = region_ids[pos]
            m = qwen.get(rid)
            if not m:
                continue
            for threshold in per_query_counts:
                if score >= threshold:
                    per_query_counts[threshold].append(score)

            # QWEN-сравнение — только если у обоих есть описание.
            if not m["description"]:
                continue
            qc, mc = norm_name(q["client"]), norm_name(m["client"])
            qb, mb = norm_name(q["brand"]), norm_name(m["brand"])
            cat_same = bool(q["category"] and m["category"] and q["category"].casefold() == m["category"].casefold())
            name_same = (bool(qc) and qc == mc) or (bool(qb) and qb == mb)
            name_any = bool((qc or qb) and (mc or mb))
            dj = jaccard(q["tokens"], m["tokens"])

            bi = bin_index(score)
            st = bin_stats[bi]
            st["pairs"] += 1
            st["name_same" if name_same else "name_diff"] += 1
            if name_any:
                st["name_any"] += 1
                st["name_match_num"] += 1 if name_same else 0
            st["cat_same" if cat_same else "cat_diff"] += 1
            st["desc_high" if dj >= 0.5 else "desc_low"] += 1
            st["desc_mid" if 0.25 <= dj < 0.5 else ""] += 1 if 0.25 <= dj < 0.5 else 0
            st["desc_num"] += 1
            st["desc_sum"] += dj
            if dj < 0.2 and not name_same:
                key = BINS[bi]
                if len(mismatch_examples[key]) < 4:
                    mismatch_examples[key].append(
                        (
                            round(score, 3),
                            q["brand"] or q["client"],
                            m["brand"] or m["client"],
                            q["description"][:100],
                            m["description"][:100],
                        )
                    )

    print(f"queries={len(query_idx)} top={args.top}")
    print(
        "queries with matches >=: "
        + " ".join(
            f"{t}: {len(v)} (avg {np.mean(v):.1f})"
            for t, v in per_query_counts.items()
        )
    )

    print("\n=== QWEN agreement по корзинам CLIP-сходства ===")
    print(
        "bin          pairs  name_eq%  cat_eq%  descJacc  desc>=.5%  desc>=.25%"
    )
    for i, (lo, hi) in enumerate(BINS):
        st = bin_stats[i]
        pairs = st["pairs"]
        if not pairs:
            continue
        name_any = st["name_any"]
        name_pct = 100 * st["name_match_num"] / name_any if name_any else float("nan")
        cat_pct = 100 * st["cat_same"] / pairs
        desc_j = st["desc_sum"] / st["desc_num"] if st["desc_num"] else float("nan")
        desc_hi = 100 * st["desc_high"] / st["desc_num"] if st["desc_num"] else float("nan")
        desc_mid = 100 * (st["desc_high"] + st["desc_mid"]) / st["desc_num"] if st["desc_num"] else float("nan")
        print(
            f"{lo:.2f}-{hi:.2f}  {pairs:6d}  {name_pct:7.1f}  {cat_pct:6.1f}  "
            f"{desc_j:7.3f}  {desc_hi:8.1f}  {desc_mid:9.1f}"
        )

    print("\n=== Примеры: низкое совпадение описаний и имени ===")
    for key in [(0.6, 0.65), (0.65, 0.7), (0.7, 0.75), (0.75, 0.8), (0.8, 0.85), (0.85, 0.9), (0.9, 0.95)]:
        examples = mismatch_examples.get(key) or []
        if not examples:
            continue
        print(f"\n-- {key[0]:.2f}-{key[1]:.2f}")
        for score, nb1, nb2, d1, d2 in examples[:3]:
            print(f"  {score:.3f} | {nb1!r} vs {nb2!r}")
            print(f"        A: {d1}")
            print(f"        B: {d2}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

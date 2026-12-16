#!/usr/bin/env python
"""
Часто путаемые адреса: пары адресов, которые DINO ставит рядом
(малый отрыв топ-2 адресов-кандидатов) и расхождения с именами файлов.

Для топ-пар дополнительно считаем точность вариантов:
текущий путь / лучший слепок пары по DINO / якорь серии.

Использование: python scripts/confusion_pairs.py
"""

from __future__ import annotations

import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app.ingest.database import get_connection  # noqa: E402

MARGIN = 0.03


def name_tokens(simple: str) -> tuple[str, str] | None:
    text = (simple or "").lower()
    house_match = re.search(r"\d+(?:[-/]\d+)?", text)
    if not house_match:
        return None
    street_tokens = re.findall(r"[a-zа-яё]{4,}", text[: house_match.start()])
    if not street_tokens:
        return None
    return street_tokens[0], house_match.group(0)


def main() -> int:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT address_id, number, simple_address, format
                FROM public.address_directory WHERE active
                """
            )
            addresses = {
                int(aid): {
                    "number": str(num or "").strip(),
                    "simple": simple or "",
                    "format": fmt or "",
                }
                for aid, num, simple, fmt in cur.fetchall()
            }
            cur.execute(
                """
                SELECT af.address_id, af.fingerprint_id
                FROM public.address_fingerprints AS af
                JOIN public.fingerprints AS reg
                  ON reg.fingerprint_id = af.fingerprint_id AND reg.active
                WHERE af.active
                """
            )
            address_by_fp: dict[str, int] = {}
            fps_by_address: dict[int, list[str]] = defaultdict(list)
            for aid, fp in cur.fetchall():
                address_by_fp[str(fp).lower()] = int(aid)
                fps_by_address[int(aid)].append(str(fp).lower())

            cur.execute(
                """
                SELECT DISTINCT ON (photo_id)
                       photo_id, dino_run_id, hybrid_final_id
                FROM public.hybrid_results
                WHERE status = 'DONE'
                ORDER BY photo_id, finished_at DESC NULLS LAST, hybrid_run_id DESC
                """
            )
            latest = {
                str(pid): {
                    "dino_run": dino,
                    "final": str(fin).lower() if fin else None,
                }
                for pid, dino, fin in cur.fetchall()
            }
            cur.execute("SELECT photo_id, address_id FROM public.photo_address_overrides")
            overrides = {str(pid): int(a) for pid, a in cur.fetchall()}
            cur.execute("SELECT photo_id, filename, taken_at, source_path FROM public.photos")
            photos = {
                str(pid): {
                    "filename": fn or "",
                    "taken": taken,
                    "dir": path.rsplit("/", 1)[0] if path else "",
                }
                for pid, fn, taken, path in cur.fetchall()
            }

    def assigned(pid: str) -> int | None:
        if pid in overrides:
            return overrides[pid]
        final = (latest.get(pid) or {}).get("final")
        return address_by_fp.get(final) if final else None

    # --- кандидаты: лучший скор на адрес по последнему dino_run ---
    run_to_photo: dict[int, list[str]] = defaultdict(list)
    for pid, row in latest.items():
        if row["dino_run"]:
            run_to_photo[int(row["dino_run"])].append(pid)

    cand_by_photo: dict[str, dict[int, float]] = defaultdict(dict)
    with get_connection() as conn:
        with conn.cursor() as cur:
            runs = sorted(run_to_photo)
            for start in range(0, len(runs), 4000):
                chunk = runs[start : start + 4000]
                cur.execute(
                    """
                    SELECT run_id, fingerprint_id, score
                    FROM public.dino_candidates
                    WHERE run_id = ANY(%s)
                    """,
                    (chunk,),
                )
                for run_id, fp, score in cur.fetchall():
                    aid = address_by_fp.get(str(fp).lower())
                    if aid is None:
                        continue
                    for pid in run_to_photo.get(int(run_id), []):
                        current = cand_by_photo[pid].get(aid)
                        if current is None or float(score) > current:
                            cand_by_photo[pid][aid] = float(score)

    pair_counts: Counter = Counter()
    for pid, scores in cand_by_photo.items():
        if len(scores) < 2:
            continue
        ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
        (a1, s1), (a2, s2) = ranked[0], ranked[1]
        if s1 - s2 < MARGIN:
            pair_counts[tuple(sorted((a1, a2)))] += 1

    print("=== top confused pairs by DINO margin <0.03 ===")
    top_pairs = pair_counts.most_common(15)
    for (a, b), count in top_pairs:
        print(
            f"{count:5d}  #{a} {addresses[a]['simple']} [{addresses[a]['format']}] "
            f"<-> #{b} {addresses[b]['simple']} [{addresses[b]['format']}]"
        )

    # --- расхождения с именами файлов ---
    matchers = {
        aid: tokens
        for aid, info in addresses.items()
        if (tokens := name_tokens(info["simple"]))
    }
    mismatch_pairs: Counter = Counter()
    for pid, info in photos.items():
        low = info["filename"].lower()
        matched = [
            aid
            for aid, (street, house) in matchers.items()
            if street in low
            and re.search(rf"(?<![0-9]){re.escape(house)}(?![0-9])", low)
        ]
        if len(matched) != 1:
            continue
        expected = matched[0]
        got = assigned(pid)
        if got != expected:
            mismatch_pairs[(expected, got)] += 1

    print("\n=== top filename mismatches (filename -> assigned) ===")
    for (expected, got), count in mismatch_pairs.most_common(15):
        exp_name = addresses[expected]["simple"]
        got_name = addresses[got]["simple"] if got in addresses else f"#{got}"
        print(f"{count:5d}  #{expected} {exp_name} -> #{got} {got_name}")

    # --- мини-эксперимент по топ-парам DINO ---
    ordered = sorted(
        ((pid, info) for pid, info in photos.items() if info["taken"]),
        key=lambda kv: (kv[1]["dir"], kv[1]["taken"]),
    )
    groups: list[list[str]] = []
    current: list[str] = []
    last = None
    for pid, info in ordered:
        if (
            last is not None
            and info["dir"] == last[1]["dir"]
            and (info["taken"] - last[1]["taken"]).total_seconds() <= 10
        ):
            current.append(pid)
        else:
            if current:
                groups.append(current)
            current = [pid]
        last = (pid, info)
    if current:
        groups.append(current)
    group_of = {pid: i for i, g in enumerate(groups) for pid in g}

    def series_anchor(pid: str, pair: tuple[int, int]) -> int | None:
        votes = Counter()
        for mate in groups[group_of[pid]] if pid in group_of else []:
            if mate == pid:
                continue
            aid = assigned(mate)
            if aid in pair:
                votes[aid] += 1
        total = sum(votes.values())
        if total >= 2:
            top, count = votes.most_common(1)[0]
            if count / total >= 0.75:
                return top
        return None

    print("\n=== top pairs: accuracy by filename GT ===")
    seen_pairs = []
    for (a, b), _count in top_pairs:
        if (a, b) in seen_pairs:
            continue
        seen_pairs.append((a, b))
        pair = (a, b)
        gt_ids = []
        for pid, info in photos.items():
            low = info["filename"].lower()
            matched = [
                aid
                for aid in pair
                if aid in matchers
                and matchers[aid][0] in low
                and re.search(
                    rf"(?<![0-9]){re.escape(matchers[aid][1])}(?![0-9])", low
                )
            ]
            if len(matched) == 1:
                gt_ids.append((pid, matched[0]))
        if len(gt_ids) < 30:
            continue

        def acc(predict):
            ok = bad = none = 0
            for pid, gt in gt_ids:
                predicted = predict(pid)
                if predicted is None:
                    none += 1
                elif predicted == gt:
                    ok += 1
                else:
                    bad += 1
            return ok, bad, none

        def v_dino_pair(pid):
            scores = {
                aid: cand_by_photo[pid][aid]
                for aid in pair
                if aid in cand_by_photo.get(pid, {})
            }
            if not scores:
                return None
            return max(scores, key=scores.get)

        cur_ok, cur_bad, cur_none = acc(
            lambda pid: assigned(pid) if assigned(pid) in pair else None
        )
        dino_ok, dino_bad, dino_none = acc(v_dino_pair)
        anchor_ok, anchor_bad, anchor_none = acc(
            lambda pid: series_anchor(pid, pair)
        )
        print(
            f"#{a} {addresses[a]['simple']} <-> #{b} {addresses[b]['simple']}: "
            f"GT={len(gt_ids)} current ok={cur_ok} bad={cur_bad} none={cur_none} | "
            f"dino ok={dino_ok} bad={dino_bad} none={dino_none} | "
            f"series ok={anchor_ok} bad={anchor_bad} none={anchor_none}",
            flush=True,
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

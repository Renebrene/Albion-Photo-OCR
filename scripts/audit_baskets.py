#!/usr/bin/env python
"""
Аудит корзин (адресов справочника): где распознавание не 100% и почему.

Метрики по каждому адресу:
  * коллизии номера таблички (один номер у нескольких адресов);
  * нет активных слепков (DINO адрес не назначает);
  * доля спорных вердиктов (hybrid_margin < 0.015) среди назначенных;
  * «загрязнение кандидатами»: слепок в кандидатах многих фото,
    но финалом становится редко;
  * согласие с именами файлов: фото, чьё имя сильно указывает на адрес
    (улица + номер дома из simple_address), назначено именно ему.

Использование: python scripts/audit_baskets.py [--min-photos 20]
"""

from __future__ import annotations

import argparse
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app.ingest.database import get_connection  # noqa: E402

DISPUTED_MARGIN = 0.015


def name_tokens(simple: str) -> tuple[str, str] | None:
    """(улица, дом) из simple_address; None — имя не годится для сверки."""

    text = (simple or "").lower()
    house_match = re.search(r"\d+(?:[-/]\d+)?", text)
    if not house_match:
        return None
    street_tokens = re.findall(r"[a-zа-яё]{4,}", text[: house_match.start()])
    if not street_tokens:
        return None
    return street_tokens[0], house_match.group(0)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--min-photos", type=int, default=20)
    args = parser.parse_args()

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT address_id, number, simple_address, format
                FROM public.address_directory
                WHERE active
                ORDER BY address_id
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
            fps_by_address: dict[int, list[str]] = defaultdict(list)
            address_by_fp: dict[str, int] = {}
            for aid, fp in cur.fetchall():
                fps_by_address[int(aid)].append(str(fp))
                address_by_fp[str(fp).lower()] = int(aid)

            cur.execute(
                """
                SELECT DISTINCT ON (photo_id)
                       photo_id, dino_run_id, hybrid_final_id, hybrid_margin
                FROM public.hybrid_results
                WHERE status = 'DONE'
                ORDER BY photo_id, finished_at DESC NULLS LAST, hybrid_run_id DESC
                """
            )
            latest = {
                str(pid): {
                    "dino_run": dino,
                    "final": str(fin).lower() if fin else None,
                    "margin": float(margin) if margin is not None else None,
                }
                for pid, dino, fin, margin in cur.fetchall()
            }

            cur.execute("SELECT photo_id, address_id FROM public.photo_address_overrides")
            overrides = {str(pid): int(a) for pid, a in cur.fetchall()}

            cur.execute("SELECT photo_id, filename FROM public.photos")
            filenames = {str(pid): fn or "" for pid, fn in cur.fetchall()}

            dino_runs = sorted(
                {v["dino_run"] for v in latest.values() if v["dino_run"]}
            )
            candidate_hits: Counter = Counter()
            if dino_runs:
                run_to_photo = {
                    v["dino_run"]: pid
                    for pid, v in latest.items()
                    if v["dino_run"]
                }
                cur.execute(
                    """
                    SELECT run_id, fingerprint_id
                    FROM public.dino_candidates
                    WHERE run_id = ANY(%s)
                    """,
                    (dino_runs,),
                )
                seen: set[tuple[str, str]] = set()
                for run_id, fp in cur.fetchall():
                    pid = run_to_photo.get(int(run_id))
                    if pid and (pid, str(fp).lower()) not in seen:
                        seen.add((pid, str(fp).lower()))
                        candidate_hits[str(fp).lower()] += 1

    def assigned_address(pid: str) -> int | None:
        if pid in overrides:
            return overrides[pid]
        final = (latest.get(pid) or {}).get("final")
        return address_by_fp.get(final) if final else None

    # --- коллизии номеров ---
    by_number: dict[str, list[int]] = defaultdict(list)
    for aid, info in addresses.items():
        if info["number"]:
            by_number[info["number"]].append(aid)
    collisions = {n: ids for n, ids in by_number.items() if len(ids) > 1}

    # --- счётчики назначений и спорности ---
    assigned_counts: Counter = Counter()
    disputed_counts: Counter = Counter()
    final_counts: Counter = Counter()
    for pid, row in latest.items():
        final = row["final"]
        if final:
            final_counts[final] += 1
        aid = assigned_address(pid)
        if aid is not None:
            assigned_counts[aid] += 1
            if row["margin"] is not None and row["margin"] < DISPUTED_MARGIN:
                disputed_counts[aid] += 1

    # --- сверка с именами файлов ---
    matchers: dict[int, tuple[str, str]] = {}
    for aid, info in addresses.items():
        tokens = name_tokens(info["simple"])
        if tokens:
            matchers[aid] = tokens

    filename_total: Counter = Counter()
    filename_agree: Counter = Counter()
    for pid, filename in filenames.items():
        low = filename.lower()
        matched = [
            aid
            for aid, (street, house) in matchers.items()
            if street in low
            and re.search(rf"(?<![0-9]){re.escape(house)}(?![0-9])", low)
        ]
        if len(matched) != 1:
            continue
        aid = matched[0]
        filename_total[aid] += 1
        if assigned_address(pid) == aid:
            filename_agree[aid] += 1

    # --- сборка строк ---
    rows = []
    for aid, info in addresses.items():
        assigned = assigned_counts.get(aid, 0)
        fps = fps_by_address.get(aid, [])
        cand_hits = sum(candidate_hits.get(fp.lower(), 0) for fp in fps)
        fin_hits = sum(final_counts.get(fp.lower(), 0) for fp in fps)
        total_named = filename_total.get(aid, 0)
        agree = filename_agree.get(aid, 0)
        tags = []
        if info["number"] and info["number"] in collisions:
            tags.append(f"NUM_COLLISION({info['number']}:{len(collisions[info['number']])})")
        if info["number"] and not fps:
            tags.append("NO_FINGERPRINTS")
        if assigned >= args.min_photos and disputed_counts.get(aid, 0) / max(assigned, 1) >= 0.3:
            tags.append(f"LOW_MARGIN({disputed_counts[aid]}/{assigned})")
        if total_named >= args.min_photos and agree / total_named < 0.9:
            tags.append(f"FILENAME_MISMATCH({agree}/{total_named})")
        if cand_hits >= 100 and fin_hits and cand_hits / max(fin_hits, 1) >= 20:
            tags.append(f"CAND_POLLUTION(cand={cand_hits},final={fin_hits})")
        if not tags:
            continue
        rows.append(
            (
                aid,
                info["simple"] or "(без имени)",
                info["format"],
                info["number"],
                assigned,
                " ".join(tags),
            )
        )

    rows.sort(key=lambda r: (r[5].split("(")[0], -r[4]))
    print(f"addresses={len(addresses)} problem_rows={len(rows)}")
    for aid, simple, fmt, number, assigned, tags in rows:
        print(f"#{aid} [{fmt}] num={number or '-'} assigned={assigned} {simple} :: {tags}")

    print("\n--- plate-number collision groups ---")
    for number, ids in sorted(collisions.items()):
        details = "; ".join(
            f"#{aid} {addresses[aid]['simple'] or addresses[aid]['format']}"
            for aid in ids
        )
        print(f"number={number}: {details}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

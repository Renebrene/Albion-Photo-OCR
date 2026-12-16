#!/usr/bin/env python
"""
Офлайн-сравнение вариантов определения стороны «дабла» Малиновского 25.

Размеченная выборка: фото с прочитанной табличкой 3623/3659 и направлением
в имени файла («дватора» — Доватора, «стачк» — Стачки). Варианты не пишут
в БД, только считают согласие с именем файла.

Использование: python scripts/experiment_double_variants.py
"""

from __future__ import annotations

import sys
from collections import Counter, defaultdict
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app.hybrid.overloads import (  # noqa: E402
    DOUBLE_SCOPE,
    _crop_histogram,
    classify_color,
    color_stats_for_vectors,
)
from app.ingest.database import get_connection  # noqa: E402

SCREEN_SIDE = {"3623": "dovatora", "3659": "stachki"}
STATIC_SIDE = {"3623": "stachki", "3659": "dovatora"}


def filename_side(filename: str) -> str | None:
    low = filename.lower()
    if "доватор" in low or "доавтор" in low:
        return "dovatora"
    if "стачк" in low:
        return "stachki"
    return None


def main() -> int:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT af.address_id, af.fingerprint_id
                FROM public.address_fingerprints AS af
                JOIN public.fingerprints AS reg
                  ON reg.fingerprint_id = af.fingerprint_id AND reg.active
                WHERE af.active AND af.address_id IN (192, 193)
                ORDER BY af.address_id, af.fingerprint_id
                """
            )
            fp_by_address = {int(a): str(f) for a, f in cur.fetchall()}
            scope_fps = set(fp_by_address.values())
            fp_side = {
                fp: ("dovatora" if addr == 193 else "stachki")
                for addr, fp in fp_by_address.items()
            }

            cur.execute(
                """
                WITH latest AS (
                    SELECT DISTINCT ON (photo_id)
                           photo_id, hybrid_run_id, dino_run_id, hybrid_final_id,
                           hybrid_original_id
                    FROM public.hybrid_results
                    WHERE status = 'DONE'
                    ORDER BY photo_id, finished_at DESC NULLS LAST, hybrid_run_id DESC
                )
                SELECT photo_id, hybrid_run_id, dino_run_id, hybrid_final_id,
                       hybrid_original_id
                FROM latest
                WHERE hybrid_final_id = ANY(%s)
                   OR EXISTS (
                        SELECT 1 FROM public.dino_candidates AS c
                        WHERE c.run_id = latest.dino_run_id
                          AND c.fingerprint_id = ANY(%s)
                      )
                """,
                (sorted(scope_fps), sorted(scope_fps)),
            )
            latest_rows = cur.fetchall()

            cur.execute(
                """
                SELECT photo_id FROM public.photo_regions
                WHERE kind = 'billboard' AND plate_status = 'DONE'
                  AND plate_number = ANY(%s)
                """,
                (sorted(DOUBLE_SCOPE),),
            )
            plate_ids = {str(r[0]) for r in cur.fetchall()}

    latest = {
        str(pid): {"run": run, "dino_run": dino, "final": fin, "original": orig}
        for pid, run, dino, fin, orig in latest_rows
    }
    original_side = {
        pid: fp_side.get(str(v["original"])) if v["original"] else None
        for pid, v in latest.items()
    }
    suspected = set(latest) | plate_ids

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT photo_id, filename, taken_at, source_path
                FROM public.photos WHERE photo_id = ANY(%s)
                """,
                (sorted(suspected),),
            )
            photos = {
                str(pid): {
                    "filename": fn,
                    "taken": taken,
                    "dir": path.rsplit("/", 1)[0] if path else "",
                }
                for pid, fn, taken, path in cur.fetchall()
            }

            cur.execute(
                """
                SELECT pr.photo_id, pr.plate_number, pr.bbox_x, pr.bbox_w,
                       pr.crop_path, p.width
                FROM public.photo_regions AS pr
                JOIN public.photos AS p ON p.photo_id = pr.photo_id
                WHERE pr.photo_id = ANY(%s) AND pr.kind = 'billboard'
                  AND pr.plate_status = 'DONE' AND pr.plate_number = ANY(%s)
                """,
                (sorted(suspected), sorted(DOUBLE_SCOPE)),
            )
            regions: dict[str, list[dict]] = defaultdict(list)
            for pid, number, bx, bw, crop, width in cur.fetchall():
                center = float(bx or 0) + 0.5 * float(bw or 0)
                regions[str(pid)].append(
                    {
                        "number": str(number),
                        "center": center / float(width) if width else center,
                        "crop": str(crop) if crop else None,
                    }
                )

            dino_runs = sorted(
                {v["dino_run"] for v in latest.values() if v["dino_run"]}
            )
            scope_scores: dict[str, dict[str, float]] = defaultdict(dict)
            best_overall: dict[str, str] = {}
            if dino_runs:
                cur.execute(
                    """
                    SELECT run_id, fingerprint_id, score, rank
                    FROM public.dino_candidates
                    WHERE run_id = ANY(%s) AND fingerprint_id = ANY(%s)
                    """,
                    (dino_runs, sorted(scope_fps)),
                )
                run_to_photo = {
                    v["dino_run"]: pid
                    for pid, v in latest.items()
                    if v["dino_run"]
                }
                for run_id, fp, score, _rank in cur.fetchall():
                    pid = run_to_photo.get(int(run_id))
                    if pid:
                        scope_scores[pid][str(fp)] = float(score)

            cur.execute(
                """
                SELECT photo_id, address_id
                FROM public.photo_address_overrides
                WHERE photo_id = ANY(%s)
                """,
                (sorted(suspected),),
            )
            overrides = {str(pid): int(addr) for pid, addr in cur.fetchall()}

    # --- серии (папка + цепочка gap<=10с по suspected) ---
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

    group_of: dict[str, int] = {}
    anchor_by_group: dict[int, str | None] = {}
    for index, group in enumerate(groups):
        votes = Counter()
        for pid in group:
            regs = sorted(regions.get(pid, []), key=lambda r: r["center"])
            if len(regs) >= 2 and len({r["number"] for r in regs}) >= 2:
                votes[regs[-1]["number"]] += 1
            group_of[pid] = index
        anchor_by_group[index] = votes.most_common(1)[0][0] if votes else None

    # --- цвет серии по номеру (только для групп размеченной выборки) ---
    color_class: dict[tuple[int, str], str | None] = {}
    histogram_cache: dict[str, tuple | None] = {}

    def histogram(path):
        if path not in histogram_cache:
            histogram_cache[path] = _crop_histogram(path)
        return histogram_cache[path]

    def series_color(pid: str, number: str):
        group = groups[group_of[pid]]
        key = (group_of[pid], number)
        if key in color_class:
            return color_class[key]
        vectors, times = [], []
        for mate in group:
            for region in regions.get(mate, []):
                if region["number"] != number or not region["crop"]:
                    continue
                vector = histogram(region["crop"])
                if vector is not None:
                    vectors.append(vector)
                    taken = photos[mate]["taken"]
                    times.append(taken.timestamp() if taken else None)
        stats = color_stats_for_vectors(number, vectors, times=times)
        color_class[key] = classify_color(stats)
        return color_class[key]

    # --- варианты ---
    def current_side(pid: str):
        override = overrides.get(pid)
        if override in (193, 2097):
            return "dovatora"
        if override in (192, 2094, 2095, 2096):
            return "stachki"
        if override is not None:
            return "other"
        final = (latest.get(pid) or {}).get("final")
        return fp_side.get(str(final), "other" if final else None)

    def scoped_regions(pid: str):
        return sorted(regions.get(pid, []), key=lambda r: r["center"])

    def v_geometry(pid: str):
        regs = scoped_regions(pid)
        if len(regs) >= 2 and len({r["number"] for r in regs}) >= 2:
            return SCREEN_SIDE[regs[-1]["number"]]
        if len(regs) == 1:
            return SCREEN_SIDE[regs[0]["number"]]
        return None

    def v_anchor(pid: str):
        regs = scoped_regions(pid)
        decided = v_geometry(pid) if len(regs) >= 2 else None
        if decided:
            return decided
        anchor = anchor_by_group.get(group_of.get(pid, -1))
        if regs:
            number = regs[0]["number"]
            if anchor:
                return SCREEN_SIDE[number] if number == anchor else STATIC_SIDE[number]
            return SCREEN_SIDE[number]
        if anchor:
            return SCREEN_SIDE[anchor]
        return None

    def v_anchor_color(pid: str):
        decided = v_anchor(pid)
        regs = scoped_regions(pid)
        if len(regs) == 1 and not anchor_by_group.get(group_of.get(pid, -1)):
            kind = series_color(pid, regs[0]["number"])
            if kind == "screen":
                return SCREEN_SIDE[regs[0]["number"]]
            if kind == "static":
                return STATIC_SIDE[regs[0]["number"]]
            return None
        return decided

    def v_dino_margin(pid: str):
        scores = scope_scores.get(pid, {})
        if len(scores) >= 2:
            ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
            if ranked[0][1] - ranked[1][1] >= 0.05:
                return fp_side[ranked[0][0]]
            return None
        if len(scores) == 1:
            return fp_side[next(iter(scores))]
        return None

    def v_combined(pid: str):
        decided = v_anchor_color(pid)
        if decided:
            return decided
        return v_dino_margin(pid)

    def v_static3623(pid: str):
        # Одиночная 3623 всегда призматрон (сторона Стачки).
        regs = scoped_regions(pid)
        decided = v_anchor(pid)
        if len(regs) == 1 and regs[0]["number"] == "3623" and not anchor_by_group.get(group_of.get(pid, -1)):
            return "stachki"
        return decided

    def v_dino_first_two(pid: str):
        # Две таблички: решающий DINO-отрыв сильнее геометрии; одна —
        # якорь/цвет/DINO как в V5.
        regs = scoped_regions(pid)
        if len(regs) >= 2 and len({r["number"] for r in regs}) >= 2:
            by_dino = v_dino_margin(pid)
            if by_dino:
                return by_dino
            return SCREEN_SIDE[regs[-1]["number"]]
        return v_combined(pid)

    def v_original(pid: str):
        row = latest.get(pid) or {}
        # hybrid_original_id не грузили отдельно: берём из БД ниже
        return original_side.get(pid)

    variants = {
        "V0_current": current_side,
        "V0orig_hybrid_raw": v_original,
        "V1_geometry": v_geometry,
        "V2_anchor": v_anchor,
        "V3_anchor+color": v_anchor_color,
        "V4_dino_margin": v_dino_margin,
        "V5_combined": v_combined,
        "V6_static3623": v_static3623,
        "V7_dino_first_two": v_dino_first_two,
    }

    # --- размеченная выборка: табличка области + направление в имени ---
    gt_ids = [
        pid
        for pid in plate_ids
        if filename_side(photos[pid]["filename"]) is not None
    ]

    def bucket(pid: str) -> str:
        numbers = sorted({r["number"] for r in scoped_regions(pid)})
        if len(scoped_regions(pid)) >= 2 and len(numbers) >= 2:
            return "two_plates"
        if numbers == ["3623"]:
            return "single_3623"
        if numbers == ["3659"]:
            return "single_3659"
        return "other"

    print(f"GT photos={len(gt_ids)}")
    base = Counter(bucket(pid) for pid in gt_ids)
    print("buckets:", dict(base))
    for name, predict in variants.items():
        stats: dict[str, Counter] = defaultdict(Counter)
        for pid in gt_ids:
            gt = filename_side(photos[pid]["filename"])
            predicted = predict(pid)
            outcome = (
                "none" if predicted is None
                else "correct" if predicted == gt
                else "wrong"
            )
            stats["ALL"][outcome] += 1
            stats[bucket(pid)][outcome] += 1
        line = f"{name}: "
        for key in ("ALL", "two_plates", "single_3623", "single_3659"):
            c = stats[key]
            total = c["correct"] + c["wrong"] + c["none"]
            acc = (
                f"{c['correct'] / (c['correct'] + c['wrong']):.0%}"
                if (c["correct"] + c["wrong"])
                else "—"
            )
            line += (
                f"[{key} n={total} cov={total - c['none']} "
                f"acc={acc} ok={c['correct']} bad={c['wrong']} none={c['none']}] "
            )
        print(line, flush=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

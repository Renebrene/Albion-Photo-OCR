#!/usr/bin/env python
"""
Офлайн-сравнение вариантов overload «Дачная/Вавилова» (цель — правый экран, 8310).

Разметка по именам файлов: «дачная» в имени — положительный класс,
«Вавлова без Дачной» — отрицательный (другие экраны ул. Вавилова).
Варианты не пишут в БД.

Использование: python scripts/experiment_dachnaya_variants.py
"""

from __future__ import annotations

import sys
from collections import Counter, defaultdict
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app.ingest.database import get_connection  # noqa: E402

TARGET_ADDRESS = 144
TARGET_PLATE = "8310"
GAP_SECONDS = 10.0


def main() -> int:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT af.fingerprint_id
                FROM public.address_fingerprints AS af
                JOIN public.fingerprints AS reg
                  ON reg.fingerprint_id = af.fingerprint_id AND reg.active
                WHERE af.active AND af.address_id = %s
                """,
                (TARGET_ADDRESS,),
            )
            target_fps = {str(r[0]) for r in cur.fetchall()}

            cur.execute(
                """
                WITH latest AS (
                    SELECT DISTINCT ON (photo_id)
                           photo_id, dino_run_id, hybrid_final_id
                    FROM public.hybrid_results
                    WHERE status = 'DONE'
                    ORDER BY photo_id, finished_at DESC NULLS LAST, hybrid_run_id DESC
                )
                SELECT photo_id, dino_run_id, hybrid_final_id FROM latest
                WHERE hybrid_final_id = ANY(%s)
                   OR EXISTS (
                        SELECT 1 FROM public.dino_candidates AS c
                        WHERE c.run_id = latest.dino_run_id
                          AND c.fingerprint_id = ANY(%s)
                      )
                """,
                (sorted(target_fps), sorted(target_fps)),
            )
            latest_rows = cur.fetchall()

            cur.execute(
                """
                SELECT DISTINCT photo_id FROM public.photo_regions
                WHERE kind = 'billboard' AND plate_status = 'DONE'
                  AND plate_number = %s
                """,
                (TARGET_PLATE,),
            )
            plate_ids = {str(r[0]) for r in cur.fetchall()}

    latest = {
        str(pid): {"dino_run": dino, "final": str(fin) if fin else None}
        for pid, dino, fin in latest_rows
    }
    suspected = set(latest) | plate_ids

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT photo_id, filename, taken_at, source_path
                FROM public.photos
                WHERE strpos(lower(filename), 'ачн') > 0
                   OR photo_id = ANY(%s)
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
            universe = set(photos)

            cur.execute(
                """
                SELECT pr.photo_id, pr.region_id, pr.plate_number,
                       pr.plate_status, pr.bbox_x, pr.bbox_w, p.width
                FROM public.photo_regions AS pr
                JOIN public.photos AS p ON p.photo_id = pr.photo_id
                WHERE pr.photo_id = ANY(%s) AND pr.kind = 'billboard'
                """,
                (sorted(universe),),
            )
            regions: dict[str, list[dict]] = defaultdict(list)
            for pid, rid, number, status, bx, bw, width in cur.fetchall():
                center = float(bx or 0) + 0.5 * float(bw or 0)
                regions[str(pid)].append(
                    {
                        "region_id": int(rid),
                        "number": str(number or ""),
                        "status": str(status or ""),
                        "center": center / float(width) if width else center,
                    }
                )

            dino_runs = sorted(
                {v["dino_run"] for v in latest.values() if v["dino_run"]}
            )
            cand_scores: dict[str, dict[str, float]] = defaultdict(dict)
            best_overall: dict[str, str] = {}
            if dino_runs:
                run_to_photo = {
                    v["dino_run"]: pid
                    for pid, v in latest.items()
                    if v["dino_run"] and pid in universe
                }
                cur.execute(
                    """
                    SELECT run_id, fingerprint_id, score, rank
                    FROM public.dino_candidates
                    WHERE run_id = ANY(%s)
                    """,
                    (dino_runs,),
                )
                for run_id, fp, score, rank in cur.fetchall():
                    pid = run_to_photo.get(int(run_id))
                    if not pid:
                        continue
                    if int(rank) == 1:
                        best_overall[pid] = str(fp)
                    if str(fp) in target_fps:
                        cand_scores[pid][str(fp)] = float(score)

            cur.execute(
                """
                SELECT photo_id, address_id FROM public.photo_address_overrides
                WHERE photo_id = ANY(%s)
                """,
                (sorted(universe),),
            )
            overrides = {str(pid): int(a) for pid, a in cur.fetchall()}

    def gt_label(pid: str) -> bool | None:
        name = photos[pid]["filename"].lower()
        if "ачн" in name:
            return True
        # Имя файла с кириллицей, но не про Дачную, — чужой адрес
        # (фотограф именует файлы по адресу объекта).
        if any("а" <= ch <= "я" or ch == "ё" for ch in name):
            return False
        return None

    def plates(pid: str) -> list[dict]:
        return [r for r in regions.get(pid, []) if r["number"]]

    def has_plate_8310(pid: str) -> bool:
        return any(
            r["number"] == TARGET_PLATE and r["status"] == "DONE"
            for r in regions.get(pid, [])
        )

    def final_is_target(pid: str) -> bool:
        return (latest.get(pid) or {}).get("final") in target_fps

    # Серии: папка + цепочка gap<=10с по вселенной; якорь — стабильная
    # табличка 8310 у соседей (минимум 3 номера, доля >= 0.75).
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
            and (info["taken"] - last[1]["taken"]).total_seconds() <= GAP_SECONDS
        ):
            current.append(pid)
        else:
            if current:
                groups.append(current)
            current = [pid]
        last = (pid, info)
    if current:
        groups.append(current)

    anchor_8310: dict[str, bool] = {}
    for group in groups:
        numbers = [
            r["number"]
            for pid in group
            for r in regions.get(pid, [])
            if r["number"] and r["status"] == "DONE"
        ]
        checked = False
        if len(numbers) >= 3:
            top, votes = Counter(numbers).most_common(1)[0]
            checked = top == TARGET_PLATE and votes / len(numbers) >= 0.75
        for pid in group:
            anchor_8310[pid] = checked

    def v_current(pid: str) -> bool:
        override = overrides.get(pid)
        if override is not None:
            return override == TARGET_ADDRESS
        return final_is_target(pid)

    def v_plate(pid: str) -> bool:
        return has_plate_8310(pid)

    def v_plate_or_final(pid: str) -> bool:
        return has_plate_8310(pid) or final_is_target(pid)

    def v_plate_or_best(pid: str) -> bool:
        return has_plate_8310(pid) or best_overall.get(pid) in target_fps

    def v_plate_or_cand(pid: str) -> bool:
        return has_plate_8310(pid) or bool(cand_scores.get(pid))

    def v_signature(pid: str) -> bool:
        # Табличка 8310 + прочие кропы без номера (синяя табличка соседа
        # не читается) — или единственный кроп.
        if not has_plate_8310(pid):
            return False
        return all(
            r["number"] in ("", TARGET_PLATE)
            for r in regions.get(pid, [])
        )

    def v_series(pid: str) -> bool:
        return has_plate_8310(pid) or anchor_8310.get(pid, False)

    def v_combined(pid: str) -> bool:
        return (
            has_plate_8310(pid)
            or best_overall.get(pid) in target_fps
            or anchor_8310.get(pid, False)
        )

    variants = {
        "V0_current": v_current,
        "V_plate8310": v_plate,
        "V_plate_or_final": v_plate_or_final,
        "V_plate_or_best": v_plate_or_best,
        "V_plate_or_cand": v_plate_or_cand,
        "V_signature_right": v_signature,
        "V_plate_or_series": v_series,
        "V_combined": v_combined,
    }

    gt_ids = [pid for pid in universe if gt_label(pid) is not None]
    pos = [pid for pid in gt_ids if gt_label(pid)]
    neg = [pid for pid in gt_ids if gt_label(pid) is False]
    print(f"GT pos={len(pos)} neg={len(neg)} universe={len(universe)}")

    other_numbers = Counter(
        r["number"]
        for pid in pos
        for r in regions.get(pid, [])
        if r["number"] and r["number"] != TARGET_PLATE
    )
    print("other numbers on GT-positive:", other_numbers.most_common(8))

    for name, predict in variants.items():
        tp = sum(1 for pid in pos if predict(pid))
        fp = sum(1 for pid in neg if predict(pid))
        fn = len(pos) - tp
        precision = tp / (tp + fp) if (tp + fp) else 0.0
        recall = tp / len(pos) if pos else 0.0
        print(
            f"{name}: precision={precision:.0%} recall={recall:.0%} "
            f"tp={tp} fp={fp} fn={fn}",
            flush=True,
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

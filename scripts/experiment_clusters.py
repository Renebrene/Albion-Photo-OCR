#!/usr/bin/env python
"""
Эксперименты по кластерам экранов: Космонавтов 14/14-16, Космонавтов 42,
Стачки-Зорге/41/Таганрогская (плюс Стачки 13 для контекста).

Разметка — по именам файлов (фотограф именует по адресу/стороне).
Сравнение вариантов только для чтения; в БД ничего не пишется.

Использование: python scripts/experiment_clusters.py
"""

from __future__ import annotations

import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app.ingest.database import get_connection  # noqa: E402

SCREEN_SIDE = {"3623": "dovatora", "3659": "stachki"}  # не используется, см. ниже


def gt_kosm14(low: str) -> int | None:
    has_1416 = bool(re.search(r"14\s*[-_]\s*16", low))
    if has_1416:
        if "в центр" in low or "в сторону центра" in low or "центра" in low and "квадро" not in low and "сжм" not in low:
            return 175
        if "квадро" in low or "сжм" in low or "разделительн" in low:
            return 174
        return None
    if re.search(r"космонавтов[^0-9]*14а", low) or "космонавтов 14 в центр" in low or "космонавтов_14_" in low:
        return 173
    return None


def gt_kosm42(low: str) -> int | None:
    if not re.search(r"(?<![0-9])42(?![0-9])", low):
        return None
    if "в центр" in low or re.search(r"42[ _]б([^0-9]|$)", low):
        return 179
    if "сжм" in low or "север" in low or re.search(r"42[ _]а([^0-9]|$)", low):
        return 180
    return None


def gt_stachki(low: str) -> int | None:
    if "таганрогская" in low and re.search(r"(?<![0-9])157", low):
        return 220
    if "стачки" in low and re.search(r"(?<![0-9])41(?![0-9])", low):
        return 217
    if "стачки" in low and re.search(r"(?<![0-9])13(?![0-9])", low):
        return 213
    if "зорге" in low and "стачки" in low:
        return 211
    return None


def gt_kosm15(low: str) -> int | None:
    if re.search(r"15\s*[-_]\s*17", low) or "космонавтов_17_" in low:
        return 177
    if re.search(r"космонавт\w*[^0-9]*15(?![0-9-])", low):
        return 176
    return None


def gt_sholokhova(low: str) -> int | None:
    if "тебердинск" in low:
        return 221
    if "шолохова" not in low:
        return None
    for house, aid in ((242, 221), (304, 230), (127, 229), (83, 228), (45, 231)):
        if re.search(rf"(?<![0-9]){house}(?![0-9])", low):
            return aid
    return None


CLUSTERS = {
    "kosm14": {
        "addresses": [173, 174, 175],
        "numbers": {"8297": 173, "8071": None},  # 8071 общий для 174/175
        "gt": gt_kosm14,
    },
    "kosm42": {
        "addresses": [179, 180],
        "numbers": {"1717": None},  # общий для 179/180
        "gt": gt_kosm42,
    },
    "stachki": {
        "addresses": [211, 213, 217, 220],
        "numbers": {"3245": 211, "12200": 213, "13923": 217, "11530": 220},
        "gt": gt_stachki,
    },
    "kosm15": {
        "addresses": [176, 177],
        "numbers": {"8461": 176, "1892": 177},
        "gt": gt_kosm15,
    },
    "sholokhova": {
        "addresses": [221, 228, 229, 230, 231],
        "numbers": {
            "9264": 221,
            "13389": 228,
            "4054": 229,
            "11181": 230,
            "7669": 231,
        },
        "gt": gt_sholokhova,
    },
}

ALL_ADDRESSES = sorted({a for c in CLUSTERS.values() for a in c["addresses"]})
ALL_NUMBERS = sorted({n for c in CLUSTERS.values() for n in c["numbers"]})


def main() -> int:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT af.address_id, af.fingerprint_id
                FROM public.address_fingerprints AS af
                JOIN public.fingerprints AS reg
                  ON reg.fingerprint_id = af.fingerprint_id AND reg.active
                WHERE af.active AND af.address_id = ANY(%s)
                """,
                (ALL_ADDRESSES,),
            )
            fps_by_address: dict[int, list[str]] = defaultdict(list)
            address_by_fp: dict[str, int] = {}
            for aid, fp in cur.fetchall():
                fps_by_address[int(aid)].append(str(fp))
                address_by_fp[str(fp).lower()] = int(aid)

            cur.execute(
                """
                SELECT DISTINCT ON (photo_id)
                       photo_id, dino_run_id, hybrid_final_id, hybrid_original_id
                FROM public.hybrid_results
                WHERE status = 'DONE'
                ORDER BY photo_id, finished_at DESC NULLS LAST, hybrid_run_id DESC
                """
            )
            latest = {
                str(pid): {
                    "dino_run": dino,
                    "final": str(fin).lower() if fin else None,
                    "original": str(orig).lower() if orig else None,
                }
                for pid, dino, fin, orig in cur.fetchall()
            }

            cur.execute(
                """
                SELECT pr.photo_id, pr.plate_number, pr.bbox_x, pr.bbox_w, p.width
                FROM public.photo_regions AS pr
                JOIN public.photos AS p ON p.photo_id = pr.photo_id
                WHERE pr.kind = 'billboard' AND pr.plate_status = 'DONE'
                  AND pr.plate_number = ANY(%s)
                """,
                (ALL_NUMBERS,),
            )
            regions: dict[str, list[dict]] = defaultdict(list)
            plate_photo_ids = set()
            for pid, number, bx, bw, width in cur.fetchall():
                center = float(bx or 0) + 0.5 * float(bw or 0)
                regions[str(pid)].append(
                    {
                        "number": str(number),
                        "center": center / float(width) if width else center,
                    }
                )
                plate_photo_ids.add(str(pid))

            cur.execute(
                "SELECT photo_id, filename, taken_at, source_path FROM public.photos"
            )
            photos = {
                str(pid): {
                    "filename": fn or "",
                    "taken": taken,
                    "dir": path.rsplit("/", 1)[0] if path else "",
                }
                for pid, fn, taken, path in cur.fetchall()
            }

            cur.execute(
                "SELECT photo_id, address_id FROM public.photo_address_overrides"
            )
            overrides = {str(pid): int(a) for pid, a in cur.fetchall()}

    # Подозреваемые по кластерам: final/original в слепках кластера ИЛИ
    # табличка кластера ИЛИ имя файла размечено.
    def cluster_of_fp(fp: str | None) -> str | None:
        if not fp:
            return None
        aid = address_by_fp.get(fp)
        for name, cfg in CLUSTERS.items():
            if aid in cfg["addresses"]:
                return name
        return None

    suspected: dict[str, set[str]] = defaultdict(set)
    for pid, row in latest.items():
        for fp in (row["final"], row["original"]):
            cluster = cluster_of_fp(fp)
            if cluster:
                suspected[cluster].add(pid)
    for pid, regs in regions.items():
        for name, cfg in CLUSTERS.items():
            if {r["number"] for r in regs} & set(cfg["numbers"]):
                suspected[name].add(pid)
    for pid, info in photos.items():
        low = info["filename"].lower()
        for name, cfg in CLUSTERS.items():
            if cfg["gt"](low) is not None:
                suspected[name].add(pid)

    universe = set()
    for ids in suspected.values():
        universe |= ids

    # Кандидаты только для подозреваемых прогонов.
    dino_runs = sorted(
        {
            latest[pid]["dino_run"]
            for pid in universe
            if pid in latest and latest[pid]["dino_run"]
        }
    )
    cand_scores: dict[str, dict[str, float]] = defaultdict(dict)
    with get_connection() as conn:
        with conn.cursor() as cur:
            if dino_runs:
                run_to_photo: dict[int, list[str]] = defaultdict(list)
                for pid in universe:
                    run = (latest.get(pid) or {}).get("dino_run")
                    if run:
                        run_to_photo[int(run)].append(pid)
                cur.execute(
                    """
                    SELECT run_id, fingerprint_id, score
                    FROM public.dino_candidates
                    WHERE run_id = ANY(%s) AND fingerprint_id = ANY(%s)
                    """,
                    (dino_runs, sorted(address_by_fp)),
                )
                for run_id, fp, score in cur.fetchall():
                    for pid in run_to_photo.get(int(run_id), []):
                        cand_scores[pid][str(fp).lower()] = float(score)

    # Серии по вселенной: папка + цепочка gap<=10с.
    ordered = sorted(
        ((pid, photos[pid]) for pid in universe if photos[pid]["taken"]),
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
    group_of: dict[str, int] = {
        pid: index for index, group in enumerate(groups) for pid in group
    }

    def assigned(pid: str) -> int | None:
        if pid in overrides:
            return overrides[pid]
        final = (latest.get(pid) or {}).get("final")
        return address_by_fp.get(final) if final else None

    def original_address(pid: str) -> int | None:
        original = (latest.get(pid) or {}).get("original")
        return address_by_fp.get(original) if original else None

    def plate_numbers(pid: str) -> list[str]:
        regs = sorted(regions.get(pid, []), key=lambda r: r["center"])
        return [r["number"] for r in regs]

    def series_anchor(pid: str, cfg) -> int | None:
        group = groups[group_of[pid]] if pid in group_of else []
        votes = Counter()
        for mate in group:
            if mate == pid:
                continue
            aid = assigned(mate)
            if aid in cfg["addresses"]:
                votes[aid] += 1
        if sum(votes.values()) >= 2:
            top, count = votes.most_common(1)[0]
            if count / sum(votes.values()) >= 0.75:
                return top
        # Якорь по табличкам соседей с однозначным владельцем.
        number_votes = Counter()
        for mate in group:
            if mate == pid:
                continue
            for number in plate_numbers(mate):
                owner = cfg["numbers"].get(number)
                if owner:
                    number_votes[owner] += 1
        if sum(number_votes.values()) >= 2:
            top, count = number_votes.most_common(1)[0]
            if count / sum(number_votes.values()) >= 0.75:
                return top
        return None

    def evaluate(cluster_name: str, cfg) -> None:
        gt_ids = [
            pid
            for pid in universe
            if cfg["gt"](photos[pid]["filename"].lower()) is not None
        ]

        def v_current(pid):
            aid = assigned(pid)
            return aid if aid in cfg["addresses"] else None

        def v_original(pid):
            aid = original_address(pid)
            return aid if aid in cfg["addresses"] else None

        def v_plate(pid):
            owners = {
                cfg["numbers"][n]
                for n in plate_numbers(pid)
                if cfg["numbers"].get(n)
            }
            return owners.pop() if len(owners) == 1 else None

        def v_dino(pid):
            best_fp, best_score = None, -1.0
            for fp, score in cand_scores.get(pid, {}).items():
                if score > best_score:
                    best_fp, best_score = fp, score
            return address_by_fp.get(best_fp) if best_fp else None

        def v_geo(pid):
            regs = sorted(regions.get(pid, []), key=lambda r: r["center"])
            numbers = [r["number"] for r in regs]
            if len(numbers) >= 2 and len(set(numbers)) >= 2:
                owner = cfg["numbers"].get(numbers[-1]) or cfg["numbers"].get(numbers[0])
                # Правая табличка — экран; владелец по её номеру.
                return cfg["numbers"].get(numbers[-1])

            return None

        def v_series(pid):
            return series_anchor(pid, cfg)

        def v_combined(pid):
            return v_plate(pid) or v_series(pid) or v_dino(pid)

        def v_marker(pid):
            # Табличка-маркер: прочитанная табличка может принадлежать
            # соседнему экрану в кадре; устойчивая серия сильнее её.
            owners = {
                cfg["numbers"][n]
                for n in plate_numbers(pid)
                if cfg["numbers"].get(n)
            }
            plate_owner = owners.pop() if len(owners) == 1 else None
            anchor = series_anchor(pid, cfg)
            if anchor and plate_owner and anchor != plate_owner:
                return anchor
            return plate_owner or anchor or v_dino(pid)

        def v_marker2(pid):
            # Маркер по номерам соседей: большинство табличек серии
            # (не финалов) сильнее таблички этого кадра.
            owners = {
                cfg["numbers"][n]
                for n in plate_numbers(pid)
                if cfg["numbers"].get(n)
            }
            plate_owner = owners.pop() if len(owners) == 1 else None
            votes = Counter()
            for mate in groups[group_of[pid]] if pid in group_of else []:
                if mate == pid:
                    continue
                for number in plate_numbers(mate):
                    owner = cfg["numbers"].get(number)
                    if owner:
                        votes[owner] += 1
            anchor = None
            total = sum(votes.values())
            if total >= 2:
                top, count = votes.most_common(1)[0]
                if count / total >= 0.75:
                    anchor = top
            if anchor and plate_owner and anchor != plate_owner:
                return anchor
            return plate_owner or anchor or v_dino(pid)

        variants = {
            "V0_current": v_current,
            "V0orig": v_original,
            "V_plate": v_plate,
            "V_dino_best": v_dino,
            "V_geo_right": v_geo,
            "V_series": v_series,
            "V_combined_plate_series_dino": v_combined,
            "V_marker_series_over_plate": v_marker,
            "V_marker2_platevotes": v_marker2,
        }

        print(f"\n=== {cluster_name}: GT={len(gt_ids)} ===")
        print("GT classes:", Counter(cfg["gt"](photos[p]["filename"].lower()) for p in gt_ids))
        for name, predict in variants.items():
            ok = bad = none = 0
            per_class: dict[int, Counter] = defaultdict(Counter)
            for pid in gt_ids:
                gt = cfg["gt"](photos[pid]["filename"].lower())
                predicted = predict(pid)
                outcome = (
                    "none" if predicted is None
                    else "ok" if predicted == gt
                    else "bad"
                )
                per_class[gt][outcome] += 1
                if outcome == "ok":
                    ok += 1
                elif outcome == "bad":
                    bad += 1
                else:
                    none += 1
            acc = f"{ok / (ok + bad):.0%}" if (ok + bad) else "—"
            detail = " ".join(
                f"{aid}:ok{per_class[aid]['ok']}/bad{per_class[aid]['bad']}/none{per_class[aid]['none']}"
                for aid in cfg["addresses"]
            )
            print(
                f"{name}: cov={ok + bad} acc={acc} ok={ok} bad={bad} none={none} | {detail}",
                flush=True,
            )

        # Куда уходят ошибки текущего пути.
        wrong_targets = Counter()
        for pid in gt_ids:
            gt = cfg["gt"](photos[pid]["filename"].lower())
            if v_current(pid) != gt:
                wrong_targets[(gt, assigned(pid))] += 1
        print("V0 errors (gt -> assigned):", wrong_targets.most_common(8))

    for name, cfg in CLUSTERS.items():
        evaluate(name, cfg)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

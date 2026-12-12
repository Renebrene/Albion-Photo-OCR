"""Сравнение пайплайнов A / B / C на пуле съёмок сентябрь–декабрь 2026.

Методология (как договорено): сначала отдельно слои периода, потом комбинации.

* OCR-слой: номера табличек уже в БД (предыдущий массовый OCR, photo_plate).
  Свежий перечит пула (15k фото ≈ 6 ч GPU) в тест не входит; время OCR
  по вариантам оценивается по скорости run #13: 41.5 фото/мин.
* DINO-слой: для пула заново считаются embed/descriptor и ранжирование
  (full — для всех, filtered — внутри владельцев номера), как в
  number_first_experiment с --all.
* Комбинации:
    A (legacy)          — текущий гибридный вердикт (full DINO) + OCR всех.
    B (number-first)    — номер решает skip/filtered, OCR всех.
    C (DINO-first)      — full DINO + гибрид; свежий OCR только спорных
                          (hybrid_changed или margin < 0.015); внутри
                          спорных: один владелец — он, иначе filtered-выбор
                          DINO среди владельцев номера.

Качество — по размеченным фото (expected из имени файла, как в эксперименте),
общее и по месяцам съёмки. Результаты пишутся в experiment_results +
experiment_photo_rows (по одной строке-варианту, всего 3 набора по фото).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.dino.runner import DinoRunner  # noqa: E402
from app.experiments import (  # noqa: E402
    current_git_commit,
    save_experiment_photo_rows,
    save_experiment_result,
)
from app.ingest.database import get_connection  # noqa: E402
from scripts.number_first_experiment import (  # noqa: E402
    _build_cases,
    _case_proposed_address,
    _load_address_maps,
    _load_stored_candidates,
    _run_dino_case,
    _timing_report,
)

FROM_DATE = date(2026, 9, 1)
TO_DATE = date(2027, 1, 1)  # exclusive
OCR_RATE_PER_MIN = 41.5  # измерено по job elapsed run #13 (3800 фото / 5494с)
DISPUTED_MARGIN = 0.015  # как в ocr select_photo_ids(mode='disputed')


def _disputed_map(photo_ids: list[str]) -> dict[str, tuple[bool, float | None]]:
    if not photo_ids:
        return {}
    with get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT photo_id, hybrid_changed, hybrid_margin
            FROM (
                SELECT DISTINCT ON (h.photo_id) h.photo_id,
                       h.hybrid_changed, h.hybrid_margin
                FROM public.hybrid_results AS h
                WHERE h.status = 'DONE' AND h.photo_id = ANY(%s)
                ORDER BY h.photo_id, h.finished_at DESC NULLS LAST,
                         h.hybrid_run_id DESC
            ) latest
            """,
            (photo_ids,),
        )
        return {
            str(row[0]): (bool(row[1]), float(row[2]) if row[2] is not None else None)
            for row in cur.fetchall()
        }


def _filtered_address(case, fingerprint_address, actual, stored) -> int | None:
    if actual is not None:
        if actual.get("filtered_best"):
            return fingerprint_address.get(str(actual["filtered_best"]))
        if actual.get("filtered_top"):
            return fingerprint_address.get(str(actual["filtered_top"]))
    scores = (stored or {}).get(case.photo_id) or {}
    present = [
        (scores[fp], fp) for fp in case.fingerprints if fp in scores
    ]
    if present:
        return fingerprint_address.get(max(present)[1])
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", choices=("cpu", "gpu", "both"), default="gpu")
    parser.add_argument("--no-dino", action="store_true",
                        help="не гонять DINO заново, только сохранённые кандидаты")
    parser.add_argument("--all-dates", action="store_true",
                        help="весь пул фото без фильтра по дате съёмки")
    parser.add_argument("--label", default=None,
                        help="метка прогона для kind/папки отчёта (по умолчанию: all или sep_dec_2026)")
    args = parser.parse_args(argv)

    label = args.label or ("all" if args.all_dates else "sep_dec_2026")
    from_date = None if args.all_dates else FROM_DATE
    to_date = None if args.all_dates else TO_DATE

    started = time.perf_counter()
    cases_all, _meta = _build_cases(use_series=True)
    if args.all_dates:
        cases = list(cases_all)
    else:
        cases = [
            c for c in cases_all
            if c.taken_at is not None and FROM_DATE <= c.taken_at.date() < TO_DATE
        ]
    print(f"pool [{label}]: {len(cases)} / {len(cases_all)}", flush=True)
    print("modes:", dict(Counter(c.mode for c in cases)), flush=True)

    fingerprint_address = _load_address_maps()[2]
    photo_ids = [c.photo_id for c in cases]
    disputed_map = _disputed_map(photo_ids)
    stored = _load_stored_candidates(photo_ids)

    # --- DINO-слой периода (отдельно) ---
    actual: dict[str, dict] = {}
    if not args.no_dino and cases:
        runner = DinoRunner(workers=1, device=args.device)
        fingerprint_data = dict(runner.fingerprints)
        print(f"runner ready: fingerprints={len(fingerprint_data)} device={runner.device}", flush=True)
        skip_controls = 0
        for index, case in enumerate(cases, start=1):
            compare_full = case.mode != "skip"
            if case.mode == "skip" and skip_controls < 20:
                compare_full = True
                skip_controls += 1
            actual[case.photo_id] = _run_dino_case(
                runner, case, fingerprint_data, compare_full=compare_full
            )
            if index % 500 == 0 or index == len(cases):
                print(f"dino {index}/{len(cases)} {time.perf_counter() - started:.1f}s", flush=True)

    mode_counts = Counter(c.mode for c in cases)
    if actual:
        timing = _timing_report(actual, dict(mode_counts))
    else:
        # Слои уже в БД: время DINO — по среднему. Full: средний
        # dino_time_sec последнего DONE-прогона по пулу (прод-замер).
        # Filtered (B): средние avg_proposed по бакетам из full_actual.
        with get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT dino_time_sec FROM (
                    SELECT DISTINCT ON (photo_id) photo_id, dino_time_sec
                    FROM public.dino_runs
                    WHERE status = 'DONE' AND photo_id = ANY(%s)
                      AND dino_time_sec IS NOT NULL
                    ORDER BY photo_id, finished_at DESC NULLS LAST, run_id DESC
                ) latest
                """,
                (photo_ids,),
            )
            dino_times = [float(r[0]) for r in cur.fetchall()]
            cur.execute(
                """
                SELECT report FROM public.experiment_results
                WHERE kind = 'number_first' AND name = 'full_actual'
                ORDER BY id DESC LIMIT 1
                """
            )
            fa_row = cur.fetchone()
        fa_timing = ((fa_row[0] or {}).get("timing") or {}) if fa_row else {}
        avg_dino = sum(dino_times) / len(dino_times) if dino_times else 0.0
        full_sec_est = avg_dino * len(cases)
        filtered_sec_est = 0.0
        per_mode_proposed = {}
        for mode, count in mode_counts.items():
            avg_proposed = float((fa_timing.get(mode) or {}).get("avg_proposed_sec") or 0.0)
            per_mode_proposed[mode] = avg_proposed
            filtered_sec_est += count * avg_proposed
        timing = {
            "source": "stored dino_time_sec (latest DONE per photo, pool average) + full_actual per-mode avg_proposed",
            "dino_photos_with_time": len(dino_times),
            "avg_dino_time_sec_pool": round(avg_dino, 4),
            "per_mode_avg_proposed_sec_full_actual": per_mode_proposed,
            "projection": {
                "full_sec": round(full_sec_est, 1),
                "proposed_sec": round(filtered_sec_est, 1),
                "photos": len(cases),
            },
        }
    full_dino_sec = float((timing.get("projection") or {}).get("full_sec") or 0.0)
    filtered_dino_sec = float((timing.get("projection") or {}).get("proposed_sec") or 0.0)

    # --- Комбинации A / B / C + качество (общее, по месяцам, по бакетам) ---
    variants = ("A", "B", "C")
    quality: dict[str, Counter] = {v: Counter() for v in variants}
    by_month: dict[str, dict[str, Counter]] = defaultdict(
        lambda: {v: Counter() for v in variants}
    )
    by_bucket: dict[str, dict[str, Counter]] = defaultdict(
        lambda: {v: Counter() for v in variants}
    )
    changes: dict[str, Counter] = {v: Counter() for v in ("B", "C")}
    disputed_count = 0
    per_photo: dict[str, list[dict]] = {v: [] for v in variants}

    for case in cases:
        changed, margin = disputed_map.get(case.photo_id, (False, None))
        disputed = bool(changed or (margin is not None and margin < DISPUTED_MARGIN))
        disputed_count += int(disputed)

        addr_a = case.current_address
        addr_b = _case_proposed_address(
            case,
            fingerprint_address=fingerprint_address,
            actual=actual.get(case.photo_id),
            stored_scores=stored.get(case.photo_id),
        )
        addr_c = addr_a
        if disputed and case.owners:
            if len(case.owners) == 1:
                addr_c = case.owners[0]
            else:
                # Номер не выбирает между владельцами, но сужает круг до них;
                # внутри круга решает уже посчитанный DINO (filtered rank
                # по сохранённым кандидатам — без нового embed).
                filtered = _filtered_address(
                    case, fingerprint_address,
                    actual.get(case.photo_id), stored,
                )
                if filtered is not None:
                    addr_c = filtered

        assigned = {"A": addr_a, "B": addr_b, "C": addr_c}
        month = case.taken_at.strftime("%Y-%m") if case.taken_at else "unknown"
        labelled = case.expected is not None
        for v in variants:
            correct = labelled and assigned[v] == case.expected
            if labelled:
                quality[v]["labelled"] += 1
                quality[v]["ok"] += int(correct)
                by_month[month][v]["labelled"] += 1
                by_month[month][v]["ok"] += int(correct)
                by_bucket[case.mode][v]["labelled"] += 1
                by_bucket[case.mode][v]["ok"] += int(correct)
            per_photo[v].append({
                "photo_id": case.photo_id,
                "mode": v,
                "embed_sec": (actual.get(case.photo_id) or {}).get("embed_sec"),
                "descriptor_sec": (actual.get(case.photo_id) or {}).get("descriptor_sec"),
                "filtered_rank_sec": (actual.get(case.photo_id) or {}).get("filtered_rank_sec"),
                "full_rank_sec": (actual.get(case.photo_id) or {}).get("full_rank_sec"),
                "filtered_best": (actual.get(case.photo_id) or {}).get("filtered_best"),
                "full_best": (actual.get(case.photo_id) or {}).get("full_best"),
                "filtered_score": (actual.get(case.photo_id) or {}).get("filtered_score"),
                "full_score": (actual.get(case.photo_id) or {}).get("full_score"),
                "filtered_margin": (actual.get(case.photo_id) or {}).get("filtered_margin"),
                "full_margin": (actual.get(case.photo_id) or {}).get("full_margin"),
                "error": (actual.get(case.photo_id) or {}).get("error"),
                "bucket": case.mode,
                "month": month,
                "number": case.number,
                "owners": list(case.owners),
                "expected": case.expected,
                "assigned_address": assigned[v],
                "address_A": addr_a,
                "address_B": addr_b,
                "address_C": addr_c,
                "labelled": labelled,
                "correct": bool(correct) if labelled else None,
                "disputed": disputed,
                "hybrid_changed": changed,
                "hybrid_margin": margin,
                "filename": case.filename,
            })
        if labelled:
            for v in ("B", "C"):
                was_ok = addr_a == case.expected
                now_ok = assigned[v] == case.expected
                if now_ok and not was_ok:
                    changes[v]["fixed_vs_A"] += 1
                elif was_ok and not now_ok:
                    changes[v]["broken_vs_A"] += 1

    def _pct(counter: Counter) -> float | None:
        labelled = counter.get("labelled", 0)
        return round(100.0 * counter.get("ok", 0) / labelled, 2) if labelled else None

    ocr_all_sec = len(cases) / OCR_RATE_PER_MIN * 60.0
    ocr_disputed_sec = disputed_count / OCR_RATE_PER_MIN * 60.0
    totals_sec = {
        "A": full_dino_sec + ocr_all_sec,
        "B": filtered_dino_sec + ocr_all_sec,
        "C": full_dino_sec + ocr_disputed_sec,
    }

    report_shared = {
        "pool": "all photos" if args.all_dates else "taken_at in [2026-09-01, 2027-01-01)",
        "photos": len(cases),
        "modes": dict(mode_counts),
        "disputed_C": {
            "count": disputed_count,
            "share_pct": round(100.0 * disputed_count / len(cases), 2) if cases else None,
            "rule": f"hybrid_changed OR hybrid_margin < {DISPUTED_MARGIN}; "
                    "внутри спорных: 1 владелец — он, иначе filtered-выбор DINO среди владельцев",
        },
        "ocr_layer": "stored photo_plate numbers (previous mass OCR); fresh re-read excluded, time projected",
        "ocr_rate_assumption_per_min": OCR_RATE_PER_MIN,
        "ocr_seconds_projection": {"all": round(ocr_all_sec, 1), "disputed": round(ocr_disputed_sec, 1)},
        "dino_seconds_measured_projection": {"full": full_dino_sec, "number_first_filtered": filtered_dino_sec},
        "dino_timing_detail": timing,
        "avg_seconds_per_photo": {
            "A": round(totals_sec["A"] / len(cases), 4) if cases else None,
            "B": round(totals_sec["B"] / len(cases), 4) if cases else None,
            "C": round(totals_sec["C"] / len(cases), 4) if cases else None,
            "ocr_per_photo_assumed": round(60.0 / OCR_RATE_PER_MIN, 4),
        },
        "elapsed_sec": round(time.perf_counter() - started, 1),
    }

    variant_reports = {}
    for v in variants:
        variant_reports[v] = {
            "labelled": quality[v]["labelled"],
            "ok": quality[v]["ok"],
            "quality_pct": _pct(quality[v]),
            "total_seconds_projection": round(totals_sec[v], 1),
            "changes_vs_A": dict(changes.get(v, {})),
            "by_month": {
                m: {"labelled": c[v]["labelled"], "ok": c[v]["ok"], "quality_pct": _pct(c[v])}
                for m, c in sorted(by_month.items())
            },
            "by_bucket": {
                b: {"labelled": c[v]["labelled"], "ok": c[v]["ok"], "quality_pct": _pct(c[v])}
                for b, c in sorted(by_bucket.items())
            },
        }

    combined = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        **report_shared,
        "variants": variant_reports,
    }
    out_dir = Path(f"data/experiments/pipeline_compare_{label}")
    out_dir.mkdir(parents=True, exist_ok=True)
    report_path = out_dir / "report.json"
    report_path.write_text(
        json.dumps(combined, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    names = {"A": "A_legacy", "B": "B_number_first", "C": "C_dino_first_disputed"}
    git_commit = current_git_commit()
    for v in variants:
        report = {**report_shared, "generated_at": combined["generated_at"], "variant": v,
                  **variant_reports[v]}
        saved_id = save_experiment_result(
            kind=f"pipeline_compare_{label}",
            name=names[v],
            report=report,
            params={
                "from": str(from_date), "to_exclusive": str(to_date),
                "ocr_rate_per_min": OCR_RATE_PER_MIN,
                "disputed_margin": DISPUTED_MARGIN,
                "device": args.device, "actual_dino": not args.no_dino,
            },
            source_path=str(report_path),
            git_commit=git_commit,
            row_count=len(per_photo[v]),
        )
        if saved_id is not None:
            saved_rows = save_experiment_photo_rows(saved_id, per_photo[v])
            print(f"{v}: experiment_results id={saved_id} photo_rows={saved_rows}", flush=True)

    print(json.dumps(combined, ensure_ascii=False, indent=2))
    print(f"report={report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

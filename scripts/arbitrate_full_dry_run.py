"""Read-only full-base arbitration check (old vs new numbering rules).

Runs the production ``arbitrate_run`` in dry-run mode over every DONE HYBRID
run, newest first, so each photo is judged by the same final the grid shows.
Nothing is written: no overrides, no hybrid_results updates.

    .venv/bin/python scripts/arbitrate_full_dry_run.py --output report.json
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.hybrid import arbitration as arbitration_module  # noqa: E402
from app.ingest.database import get_connection  # noqa: E402
from scripts.evaluate_sorting import expected_address, load_addresses  # noqa: E402


def _address_maps() -> dict[str, int]:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT af.fingerprint_id, af.address_id
                FROM public.address_fingerprints AS af
                JOIN public.fingerprints AS f
                  ON f.fingerprint_id = af.fingerprint_id
                 AND f.active
                WHERE af.active
                """
            )
            return {str(fp): int(aid) for fp, aid in cur.fetchall()}


def _current_state() -> tuple[dict[str, str | None], dict[str, int]]:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT DISTINCT ON (photo_id) photo_id, hybrid_final_id
                FROM public.hybrid_results
                WHERE status = 'DONE'
                ORDER BY photo_id, finished_at DESC NULLS LAST,
                         hybrid_run_id DESC
                """
            )
            finals = {
                str(pid): (str(fp) if fp is not None else None)
                for pid, fp in cur.fetchall()
            }
            cur.execute(
                "SELECT photo_id, address_id FROM public.photo_address_overrides"
            )
            overrides = {str(pid): int(aid) for pid, aid in cur.fetchall()}
    return finals, overrides


def _filenames() -> dict[str, str]:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT photo_id, filename FROM public.photos")
            return {str(pid): str(fn or "") for pid, fn in cur.fetchall()}


def _done_runs() -> list[tuple[int, int]]:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT hybrid_run_id, count(*)
                FROM public.hybrid_results
                WHERE status = 'DONE'
                GROUP BY hybrid_run_id
                ORDER BY hybrid_run_id DESC
                """
            )
            return [(int(rid), int(count)) for rid, count in cur.fetchall()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args(argv)

    addresses = load_addresses()
    fp_address = _address_maps()
    current_finals, overrides = _current_state()
    filenames = _filenames()
    runs = _done_runs()

    seen: set[str] = set()
    buckets: dict[str, Counter] = defaultdict(Counter)
    kinds: Counter = Counter()
    examples: dict[str, list[dict]] = defaultdict(list)
    total_decided = 0
    total_changed = 0

    for run_id, _count in runs:
        # Older runs are mostly subsets of the newest one; skip a run when all
        # of its DONE photos were already judged by a newer run.
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT count(*)
                    FROM public.hybrid_results
                    WHERE hybrid_run_id = %s AND status = 'DONE'
                      AND NOT (photo_id = ANY(%s))
                    """,
                    (run_id, list(seen)),
                )
                unseen = int(cur.fetchone()[0])
        if seen and unseen == 0:
            continue

        summary = arbitration_module.arbitrate_run(
            run_id,
            dry_run=True,
            collect_verdicts=True,
        )
        total_decided += int(summary.get("decided") or 0)
        total_changed += int(summary.get("changed") or 0)

        for verdict in summary.get("verdicts") or []:
            photo_id = str(verdict.get("photo_id"))
            if photo_id in seen:
                continue
            seen.add(photo_id)

            if verdict.get("numbering_inserted"):
                kinds["numbering_would_insert"] += 1
            if verdict.get("number_only_non_video_screen"):
                kinds["number_only_non_video_screen"] += 1
            if verdict.get("preferred_side_a"):
                kinds["preferred_side_a"] += 1
            if verdict.get("numbering_ambiguous_non_video_screen"):
                kinds["numbering_ambiguous_non_video_screen"] += 1
            if verdict.get("changed"):
                kinds[f"changed_source:{verdict.get('source')}"] += 1

            proposed = verdict.get("numbering_address_id")
            if proposed is None:
                final_id = verdict.get("final_fingerprint_id")
                proposed = fp_address.get(str(final_id)) if final_id else None

            current = overrides.get(photo_id)
            if current is None:
                final_id = current_finals.get(photo_id)
                current = fp_address.get(str(final_id)) if final_id else None

            filename = filenames.get(photo_id) or ""
            expected = expected_address(filename, addresses)
            bucket = buckets["all"]
            bucket["photos"] += 1
            if expected is None:
                continue
            bucket["labelled"] += 1
            current_ok = current == expected
            proposed_ok = proposed == expected
            bucket["current_ok"] += int(current_ok)
            bucket["proposed_ok"] += int(proposed_ok)
            if current_ok != proposed_ok:
                key = "fixed" if proposed_ok else "broken"
                kinds[f"{key}"] += 1
                kinds[f"{key}:source={verdict.get('source')}"] += 1
                if len(examples[key]) < 30:
                    examples[key].append(
                        {
                            "photo_id": photo_id,
                            "filename": filename,
                            "current": current,
                            "proposed": proposed,
                            "expected": expected,
                            "source": verdict.get("source"),
                        }
                    )

    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "dry_run": True,
        "runs": len(runs),
        "decided_verdicts": total_decided,
        "unique_photos": len(seen),
        "changed_verdicts": total_changed,
        "address_quality": {
            "photos": buckets["all"]["photos"],
            "labelled": buckets["all"]["labelled"],
            "current_ok": buckets["all"]["current_ok"],
            "proposed_ok": buckets["all"]["proposed_ok"],
            "current_pct": round(
                100 * buckets["all"]["current_ok"] / buckets["all"]["labelled"], 2
            )
            if buckets["all"]["labelled"]
            else None,
            "proposed_pct": round(
                100 * buckets["all"]["proposed_ok"] / buckets["all"]["labelled"], 2
            )
            if buckets["all"]["labelled"]
            else None,
        },
        "kinds": dict(sorted(kinds.items())),
        "examples": dict(examples),
    }

    output = args.output or Path(
        "data/experiments/number_first/arbitration_dry_run/report.json"
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    # Дублируем отчёт в БД (experiment_results) для будущих сравнений.
    from app.experiments import current_git_commit, save_experiment_result

    saved_id = save_experiment_result(
        kind="arbitration_dry_run",
        name=output.parent.name,
        report=report,
        params={"runs": report.get("runs"), "dry_run": report.get("dry_run")},
        source_path=str(output),
        git_commit=current_git_commit(),
    )
    if saved_id is not None:
        print(f"experiment_results id={saved_id}")

    print(json.dumps({k: report[k] for k in (
        "runs", "decided_verdicts", "unique_photos", "changed_verdicts",
        "address_quality", "kinds",
    )}, ensure_ascii=False, indent=2))
    print(f"report={output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

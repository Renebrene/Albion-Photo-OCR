"""Pilot: run the real pipeline on a small photo subset in number-first mode.

Reads a stratified sample from the existing base, backs up the rows that the
pilot can touch, starts a pipeline run scoped to those photos (no INGEST, no
QWEN, no REFINE) and ticks it until it finishes.

    .venv/bin/python scripts/number_first_pilot.py --limit 30 --timeout 3600
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.ingest.database import get_connection  # noqa: E402
from app.supervisor import runs as pipeline_runs  # noqa: E402


def _sample(limit: int) -> list[dict]:
    """Stratified sample: skip, shared-number, screen and no-number photos."""

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT ad.address_id, btrim(ad.number), ad.scope, ad.panel_group
                FROM public.address_directory AS ad
                WHERE ad.active AND ad.number IS NOT NULL AND btrim(ad.number) <> ''
                """
            )
            number_owners: dict[str, set[int]] = {}
            screen_ids: set[int] = set()
            for address_id, number, scope, panel in cur.fetchall():
                number_owners.setdefault(str(number), set()).add(int(address_id))
                if (scope or "") == "screens" or (panel or "") == "screens":
                    screen_ids.add(int(address_id))

            cur.execute(
                """
                SELECT af.address_id
                FROM public.address_fingerprints AS af
                JOIN public.fingerprints AS f
                  ON f.fingerprint_id = af.fingerprint_id AND f.active
                WHERE af.active
                """
            )
            with_fp = {int(row[0]) for row in cur.fetchall()}

            cur.execute(
                """
                SELECT p.photo_id, p.filename, pp.plate_number
                FROM public.photos AS p
                JOIN public.photo_previews AS v ON v.photo_id = p.photo_id
                LEFT JOIN public.photo_plate AS pp ON pp.photo_id = p.photo_id
                ORDER BY p.photo_id
                """
            )
            rows = cur.fetchall()

    buckets: dict[str, list[dict]] = {
        "skip": [],
        "shared": [],
        "screen": [],
        "no_number": [],
    }

    for photo_id, filename, plate in rows:
        number = str(plate) if plate is not None else None
        owners = number_owners.get(number, set()) if number else set()
        item = {
            "photo_id": str(photo_id),
            "filename": str(filename or ""),
            "number": number,
            "owners": sorted(owners),
        }
        if not number:
            buckets["no_number"].append(item)
        elif owners and owners <= screen_ids:
            buckets["screen"].append(item)
        elif len(owners) == 1 and owners <= with_fp:
            buckets["skip"].append(item)
        elif len(owners) >= 2:
            buckets["shared"].append(item)

    per_bucket = max(1, limit // len(buckets))
    sample: list[dict] = []
    for name, items in buckets.items():
        chosen = items[:per_bucket]
        for item in chosen:
            item["bucket"] = name
        sample.extend(chosen)
    return sample[:limit]


def _backup(photo_ids: list[str]) -> dict:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT photo_id, address_id, source, plate_number
                FROM public.photo_address_overrides
                WHERE photo_id = ANY(%s)
                """,
                (photo_ids,),
            )
            overrides = [
                {
                    "photo_id": str(r[0]),
                    "address_id": int(r[1]),
                    "source": str(r[2]),
                    "plate_number": str(r[3]) if r[3] is not None else None,
                }
                for r in cur.fetchall()
            ]

            cur.execute(
                """
                SELECT photo_id, plate_number
                FROM public.photo_plate
                WHERE photo_id = ANY(%s)
                """,
                (photo_ids,),
            )
            plates = [
                {
                    "photo_id": str(r[0]),
                    "plate_number": str(r[1]) if r[1] is not None else None,
                }
                for r in cur.fetchall()
            ]

    return {"overrides": overrides, "plates": plates}


def _current(photo_ids: list[str]) -> dict[str, int | None]:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT ov.photo_id, ov.address_id
                FROM public.photo_address_overrides AS ov
                WHERE ov.photo_id = ANY(%s)
                """,
                (photo_ids,),
            )
            return {str(pid): int(aid) for pid, aid in cur.fetchall()}


def _stages(run_id: int) -> dict:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT stage, status, total_count, done_count, failed_count,
                       ref, message
                FROM public.pipeline_run_stages
                WHERE run_id = %s ORDER BY position
                """,
                (run_id,),
            )
            return {
                row[0]: {
                    "status": row[1],
                    "total": int(row[2] or 0),
                    "done": int(row[3] or 0),
                    "failed": int(row[4] or 0),
                    "ref": row[5] or {},
                    "message": row[6],
                }
                for row in cur.fetchall()
            }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=30)
    parser.add_argument("--timeout", type=int, default=3600)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("data/experiments/number_first/pilot/report.json"),
    )
    args = parser.parse_args(argv)

    sample = _sample(args.limit)
    photo_ids = [item["photo_id"] for item in sample]
    print(f"sample={len(photo_ids)}", Counter(item["bucket"] for item in sample))

    backup = _backup(photo_ids)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    (args.output.parent / "backup.json").write_text(
        json.dumps(backup, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    before = _current(photo_ids)

    run = pipeline_runs.create_run(
        mode="manual",
        folder=None,
        skip_qwen=True,
        skip_refine=True,
        scan_days=None,
        full_recheck=True,
        pipeline_mode="number_first",
        sample_photo_ids=photo_ids,
    )
    run_id = int(run["run_id"])
    print(f"run={run_id}")

    deadline = time.time() + args.timeout
    while time.time() < deadline:
        pipeline_runs.tick(run_id)
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT status, stage FROM public.pipeline_runs WHERE run_id = %s",
                    (run_id,),
                )
                status, stage = cur.fetchone()
        if status not in ("PENDING", "RUNNING"):
            break
        time.sleep(2)

    stages = _stages(run_id)
    after = _current(photo_ids)

    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "run_id": run_id,
        "status": status,
        "stage": stage,
        "sample": sample,
        "stages": stages,
        "before_overrides": before,
        "after_overrides": after,
        "new_overrides": {
            pid: aid for pid, aid in after.items() if pid not in before
        },
        "changed_overrides": {
            pid: {"before": before[pid], "after": aid}
            for pid, aid in after.items()
            if pid in before and before[pid] != aid
        },
        "backup": str(args.output.parent / "backup.json"),
    }

    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps({k: report[k] for k in (
        "run_id", "status", "stage", "new_overrides", "changed_overrides",
    )}, ensure_ascii=False, indent=2))
    print("stage statuses:", {k: v["status"] for k, v in stages.items()})
    print(f"report={args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

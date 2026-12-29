#!/usr/bin/env python
"""
Прогон overload-правил по кластерам адресов на всём корпусе.

Подозрение: табличка области правил ИЛИ слепок области в последнем
DONE-вердикте (финал/оригинал/кандидаты). Фото группируются по
последнему прогону HYBRID; контексты строит `build_overload_contexts`,
решения — включённые переключателями правила (вкладка «Арбитраж»).
Ручные/legacy override не трогаются; свои numbering перезаписываем.

Использование: python scripts/apply_cluster_overloads.py [--dry-run]
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app.hybrid import overloads as overloads_module  # noqa: E402
from app.hybrid.arbitration import _insert_numbering_address  # noqa: E402
from app.hybrid.database import get_run_items  # noqa: E402
from app.hybrid.overloads import (  # noqa: E402
    CLUSTER_ADDRESSES,
    DACHNAYA_ADDRESS_ID,
    DOUBLE_SCOPE,
    SCOPE_PLATES,
    build_overload_contexts,
)
from app.ingest.database import get_connection  # noqa: E402

SCOPE_ADDRESSES = sorted(
    {v["screen"] for v in DOUBLE_SCOPE.values()}
    | {DACHNAYA_ADDRESS_ID}
    | set(CLUSTER_ADDRESSES)
)


def suspected_photos(cur) -> dict[str, int | None]:
    cur.execute(
        """
        SELECT af.address_id, af.fingerprint_id
        FROM public.address_fingerprints AS af
        JOIN public.fingerprints AS reg
          ON reg.fingerprint_id = af.fingerprint_id AND reg.active
        WHERE af.active AND af.address_id = ANY(%s)
        """,
        (SCOPE_ADDRESSES,),
    )
    scope_fps = [str(row[1]) for row in cur.fetchall()]

    suspected: dict[str, int | None] = {}

    cur.execute(
        """
        WITH latest AS (
            SELECT DISTINCT ON (photo_id)
                   photo_id, hybrid_run_id, dino_run_id,
                   COALESCE(hybrid_verdict_id, hybrid_final_id)
                       AS hybrid_final_id,
                   hybrid_original_id
            FROM public.hybrid_results
            WHERE status = 'DONE'
            ORDER BY photo_id, finished_at DESC NULLS LAST, hybrid_run_id DESC
        )
        SELECT photo_id, hybrid_run_id FROM latest
        WHERE hybrid_final_id = ANY(%s)
           OR hybrid_original_id = ANY(%s)
           OR EXISTS (
                SELECT 1 FROM public.dino_candidates AS c
                WHERE c.run_id = latest.dino_run_id
                  AND c.fingerprint_id = ANY(%s)
              )
        """,
        (scope_fps, scope_fps, scope_fps),
    )
    for photo_id, run_id in cur.fetchall():
        suspected[str(photo_id)] = int(run_id)

    cur.execute(
        """
        SELECT DISTINCT photo_id FROM public.photo_regions
        WHERE kind = 'billboard' AND plate_status = 'DONE'
          AND plate_number = ANY(%s)
        """,
        (sorted(SCOPE_PLATES),),
    )
    for (photo_id,) in cur.fetchall():
        suspected.setdefault(str(photo_id), suspected.get(str(photo_id)))

    return suspected


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    enabled = overloads_module.enabled_overload_names()
    numbers_cache: dict[int, str] = {}

    def plate_of(address_id: int) -> str:
        if address_id not in numbers_cache:
            with get_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT number FROM public.address_directory
                        WHERE address_id = %s
                        """,
                        (address_id,),
                    )
                    row = cur.fetchone()
                    numbers_cache[address_id] = str(row[0] or "") if row else ""
        return numbers_cache[address_id]

    summary: Counter = Counter()
    with get_connection() as conn:
        with conn.cursor() as cur:
            suspected = suspected_photos(cur)

    summary["suspected"] = len(suspected)
    summary["suspected_without_verdict"] = sum(
        1 for run_id in suspected.values() if run_id is None
    )

    runs: dict[int, list[str]] = {}
    for photo_id, run_id in suspected.items():
        if run_id is not None:
            runs.setdefault(run_id, []).append(photo_id)

    print(
        f"suspected={summary['suspected']} "
        f"without_verdict={summary['suspected_without_verdict']} "
        f"runs={len(runs)} dry_run={args.dry_run} enabled={sorted(enabled)}",
        flush=True,
    )

    for run_id in sorted(runs, reverse=True):
        wanted = set(runs[run_id])
        items = get_run_items(run_id)
        if not items:
            summary["runs_empty"] += 1
            continue

        with get_connection() as conn:
            with conn.cursor() as cur:
                # Контексты считаются с чтением кропов (PIL) внутри
                # транзакции; без этого сервер убивал её по idle-таймауту.
                cur.execute("SET idle_in_transaction_session_timeout = 0")
                cur.execute(
                    """
                    SELECT photo_id,
                           COALESCE(hybrid_verdict_id, hybrid_final_id)
                    FROM public.hybrid_results
                    WHERE hybrid_run_id = %s AND status = 'DONE'
                    """,
                    (run_id,),
                )
                finals = {
                    str(row[0]): (str(row[1]) if row[1] is not None else None)
                    for row in cur.fetchall()
                }
                contexts = build_overload_contexts(cur, items, finals)

                for photo_id in sorted(wanted):
                    ctx = contexts.get(photo_id)
                    decision = (
                        overloads_module.decide_with_overloads(
                            ctx, enabled=enabled
                        )
                        if ctx is not None
                        else None
                    )
                    if decision is None:
                        summary["abstained"] += 1
                        continue

                    cur.execute(
                        """
                        SELECT address_id, source
                        FROM public.photo_address_overrides
                        WHERE photo_id = %s
                        """,
                        (photo_id,),
                    )
                    existing = cur.fetchone()
                    if existing and existing[1] in ("manual", "legacy"):
                        summary["override_manual_kept"] += 1
                        continue

                    summary[f"decided_{decision.address_id}"] += 1
                    summary[f"source_{decision.source}"] += 1
                    summary["decided"] += 1
                    if args.dry_run:
                        continue

                    if decision.final_fingerprint_id:
                        cur.execute(
                            """
                            UPDATE public.hybrid_results
                            SET hybrid_final_id = %s,
                                arbitrated_at = CURRENT_TIMESTAMP
                            WHERE hybrid_run_id = %s AND photo_id = %s
                              AND status = 'DONE'
                            """,
                            (decision.final_fingerprint_id, run_id, photo_id),
                        )
                    else:
                        cur.execute(
                            """
                            UPDATE public.hybrid_results
                            SET arbitrated_at = CURRENT_TIMESTAMP
                            WHERE hybrid_run_id = %s AND photo_id = %s
                              AND status = 'DONE'
                            """,
                            (run_id, photo_id),
                        )

                    if decision.address_id is not None:
                        plate_number = plate_of(decision.address_id)
                        inserted = _insert_numbering_address(
                            cur,
                            photo_id=photo_id,
                            address_id=decision.address_id,
                            plate_number=plate_number,
                        )
                        if inserted:
                            summary["override_inserted"] += 1
                        elif (
                            existing
                            and existing[1] == "numbering"
                            and int(existing[0]) != decision.address_id
                        ):
                            cur.execute(
                                """
                                UPDATE public.photo_address_overrides
                                SET address_id = %s, plate_number = %s,
                                    updated_at = CURRENT_TIMESTAMP
                                WHERE photo_id = %s
                                """,
                                (decision.address_id, plate_number, photo_id),
                            )
                            summary["override_replaced"] += 1
                        else:
                            summary["override_existing"] += 1

        print(
            f"run={run_id} wanted={len(wanted)} "
            f"decided={summary['decided']} abstained={summary['abstained']}",
            flush=True,
        )

    print("summary:", dict(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

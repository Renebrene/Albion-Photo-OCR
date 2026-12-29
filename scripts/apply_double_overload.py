#!/usr/bin/env python
"""
Прогон overload-правила «дабл» по всему корпусу.

Подозрение на Малиновского 25 — любое из:
  * прочитанная табличка 3623/3659 (DONE-регион);
  * слепок экрана 192/193 в финале последнего вердикта HYBRID;
  * слепок экрана 192/193 среди кандидатов DINO последнего вердикта.

Фото группируются по последнему DONE-прогону HYBRID: для прогона
строятся overload-контексты (геометрия табличек + цвет серии), и по
каждому подозреваемому фото правило решает. Решение пишется в БД:
``hybrid_final_id``/``arbitrated_at`` последнего вердикта и override
адреса (существующий не перезаписывается).

Использование: python scripts/apply_double_overload.py [--dry-run]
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
from app.hybrid.overloads import DOUBLE_SCOPE, build_overload_contexts  # noqa: E402
from app.ingest.database import get_connection  # noqa: E402

# Номер таблички адреса для override (у призматрона в справочнике пуст).
ADDRESS_PLATE = {192: "3659", 193: "3623", 2094: "3623", 2097: "3659"}


def suspected_photos(cur) -> dict[str, int | None]:
    """photo_id → последний DONE hybrid_run_id (или None без вердикта)."""

    cur.execute(
        """
        SELECT af.address_id, af.fingerprint_id
        FROM public.address_fingerprints AS af
        JOIN public.fingerprints AS reg
          ON reg.fingerprint_id = af.fingerprint_id AND reg.active
        WHERE af.active AND af.address_id = ANY(%s)
        """,
        ([192, 193],),
    )
    scope_fps = [str(row[1]) for row in cur.fetchall()]

    suspected: dict[str, int | None] = {}

    cur.execute(
        """
        WITH latest AS (
            SELECT DISTINCT ON (photo_id)
                   photo_id, hybrid_run_id, dino_run_id,
                   COALESCE(hybrid_verdict_id, hybrid_final_id)
                       AS hybrid_final_id
            FROM public.hybrid_results
            WHERE status = 'DONE'
            ORDER BY photo_id, finished_at DESC NULLS LAST, hybrid_run_id DESC
        )
        SELECT photo_id, hybrid_run_id FROM latest
        WHERE hybrid_final_id = ANY(%s)
           OR EXISTS (
                SELECT 1 FROM public.dino_candidates AS c
                WHERE c.run_id = latest.dino_run_id
                  AND c.fingerprint_id = ANY(%s)
              )
        """,
        (scope_fps, scope_fps),
    )
    for photo_id, run_id in cur.fetchall():
        suspected[str(photo_id)] = int(run_id)

    cur.execute(
        """
        SELECT DISTINCT photo_id FROM public.photo_regions
        WHERE kind = 'billboard' AND plate_status = 'DONE'
          AND plate_number = ANY(%s)
        """,
        (sorted(DOUBLE_SCOPE),),
    )
    for (photo_id,) in cur.fetchall():
        suspected.setdefault(str(photo_id), suspected.get(str(photo_id)))

    return suspected


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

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
        f"runs={len(runs)} dry_run={args.dry_run}",
        flush=True,
    )

    for run_id in sorted(runs):
        wanted = set(runs[run_id])
        items = get_run_items(run_id)
        if not items:
            summary["runs_empty"] += 1
            continue

        with get_connection() as conn:
            with conn.cursor() as cur:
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
                        overloads_module.decide_with_overloads(ctx)
                        if ctx is not None
                        else None
                    )
                    if decision is None:
                        summary["abstained"] += 1
                        continue

                    # Ручной/legacy override не трогаем вообще: решение
                    # человека сильнее overload. Свой же numbering
                    # перезаписываем свежим решением (правила уточнялись).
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
                            (
                                decision.final_fingerprint_id,
                                run_id,
                                photo_id,
                            ),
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
                        plate_number = ADDRESS_PLATE.get(
                            decision.address_id, ""
                        )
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
                                (
                                    decision.address_id,
                                    plate_number,
                                    photo_id,
                                ),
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

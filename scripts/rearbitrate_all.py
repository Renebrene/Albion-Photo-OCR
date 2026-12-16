#!/usr/bin/env python
"""
Переарбитраж всех DONE-прогонов HYBRID текущим кодом арбитража.

Зачем: правило «серия табличек» (нет своей таблички + малый отрыв →
номер соседей по серии решает) и overload «дабл» применяются только
при арбитраже прогона; старые прогоны их не проходили. Прогоны идут
от новейших к старым, чтобы numbering-override новейшего прогона
успел встать первым (ON CONFLICT DO NOTHING).

Использование: python scripts/rearbitrate_all.py
"""

from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app.hybrid import arbitration  # noqa: E402
from app.ingest.database import get_connection  # noqa: E402


def main() -> int:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT DISTINCT hybrid_run_id FROM public.hybrid_results
                WHERE status = 'DONE'
                ORDER BY hybrid_run_id DESC
                """
            )
            run_ids = [int(row[0]) for row in cur.fetchall()]

    print(f"runs={len(run_ids)}", flush=True)

    totals: Counter = Counter()
    for run_id in run_ids:
        try:
            summary = arbitration.arbitrate_run(run_id)
        except Exception as exc:  # noqa: BLE001 - прогон пропускаем, не падаем
            totals["failed"] += 1
            print(f"run={run_id} FAILED {type(exc).__name__}: {exc}", flush=True)
            continue

        totals["decided"] += int(summary.get("decided") or 0)
        totals["changed"] += int(summary.get("changed") or 0)
        for source, count in (summary.get("sources") or {}).items():
            totals[f"source_{source}"] += int(count)
        print(
            f"run={run_id} decided={summary.get('decided')} "
            f"changed={summary.get('changed')} sources={summary.get('sources')}",
            flush=True,
        )

    print("summary:", dict(totals), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

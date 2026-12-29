#!/usr/bin/env python
"""
Аудит и перепривязка устаревших автоматических numbering-override.

Условие: `photo_address_overrides.source = 'numbering'`, сохранённый
`plate_number` имеет ровно одного активного владельца в `address_directory`,
но сам override ведёт на другой адрес. Это устаревший авто-выбор (номер
остался прежним, а справочник/владелец номера изменился), его надо
привести к владельцу номера. `manual`/`legacy` не трогаются, а override,
у которых номер неоднозначен (0 или 2+ владельца), пропускаются.

Использование:
    python scripts/rebind_stale_numbering_overrides.py           # dry-run
    python scripts/rebind_stale_numbering_overrides.py --apply
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app.ingest.database import get_connection  # noqa: E402


def stale_overrides() -> list[tuple[str, int, str, int]]:
    """(photo_id, текущий address_id, номер, адрес-владелец номера)."""

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                WITH owners AS (
                    SELECT btrim(number) AS num,
                           array_agg(address_id) AS ids
                    FROM public.address_directory
                    WHERE active
                      AND number IS NOT NULL
                      AND btrim(number) <> ''
                    GROUP BY 1
                )
                SELECT o.photo_id, o.address_id,
                       btrim(o.plate_number) AS num, ow.ids[1]
                FROM public.photo_address_overrides AS o
                JOIN owners AS ow
                  ON ow.num = btrim(o.plate_number)
                WHERE o.source = 'numbering'
                  AND o.plate_number IS NOT NULL
                  AND array_length(ow.ids, 1) = 1
                  AND NOT (o.address_id = ANY(ow.ids))
                ORDER BY o.photo_id
                """
            )
            return [
                (str(photo_id), int(address_id), str(num), int(owner_id))
                for photo_id, address_id, num, owner_id in cur.fetchall()
            ]


def apply_rebinds(rows: list[tuple[str, int, str, int]]) -> int:
    if not rows:
        return 0
    updated = 0
    with get_connection() as conn:
        with conn.cursor() as cur:
            for photo_id, _old_address_id, num, owner_id in rows:
                cur.execute(
                    """
                    UPDATE public.photo_address_overrides AS o
                       SET address_id = %s,
                           plate_number = %s,
                           updated_at = CURRENT_TIMESTAMP
                     WHERE o.photo_id = %s
                       AND o.source = 'numbering'
                       AND o.plate_number IS NOT NULL
                       AND btrim(o.plate_number) = %s
                       AND o.address_id <> %s
                    """,
                    (owner_id, num, photo_id, num, owner_id),
                )
                updated += cur.rowcount
    return updated


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="записать изменения")
    args = parser.parse_args()

    rows = stale_overrides()
    by_owner: Counter = Counter((old, num, owner) for _pid, old, num, owner in rows)
    print(f"stale numbering overrides: {len(rows)}")
    for (old, num, owner), count in by_owner.most_common():
        print(f"  {count:3}  address {old} -> {owner}  (номер {num})")

    if not args.apply:
        print("dry-run: изменения не записаны (используйте --apply)")
        return 0

    updated = apply_rebinds(rows)
    print(f"updated rows: {updated}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Number-first planning for the DINO stage.

Before DINO runs, look at the plate numbers already stored by OCR.  When a
number belongs to exactly one active address that has fingerprints, the photo
can be assigned that address directly — DINO would only confirm what the
number already says.  Everything ambiguous still goes to DINO.

The module is read-only on planning; ``apply_overrides`` writes the automatic
``numbering`` overrides for the skipped photos.  Manual and legacy overrides
are never replaced; a stale automatic ``numbering`` override is rebound to the
current number's owner.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Iterable
import os

from app.hybrid.series import plate_series_corrections
from app.ingest.database import get_connection

MODE_SKIP = "skip"
MODE_FILTERED_2 = "filtered_2"
MODE_FILTERED_3PLUS = "filtered_3plus"
MODE_ZERO_FP = "zero_fp"
MODE_UNKNOWN = "unknown_number"
MODE_NO_NUMBER = "no_number"


@dataclass
class NumberFirstPlan:
    """What DINO still has to do and which photos are resolved by number."""

    dino_ids: list[str] = field(default_factory=list)
    assignments: dict[str, int] = field(default_factory=dict)
    modes: Counter = field(default_factory=Counter)
    numbers: dict[str, str] = field(default_factory=dict)


def _address_maps() -> tuple[dict[str, set[int]], dict[int, list[str]]]:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT address_id, btrim(number)
                FROM public.address_directory
                WHERE active
                  AND number IS NOT NULL
                  AND btrim(number) <> ''
                """
            )
            number_to_addresses: dict[str, set[int]] = defaultdict(set)
            for address_id, number in cur.fetchall():
                number_to_addresses[str(number)].add(int(address_id))

            cur.execute(
                """
                SELECT af.address_id, af.fingerprint_id
                FROM public.address_fingerprints AS af
                JOIN public.fingerprints AS f
                  ON f.fingerprint_id = af.fingerprint_id AND f.active
                WHERE af.active
                ORDER BY af.address_id, af.fingerprint_id
                """
            )
            address_fingerprints: dict[int, list[str]] = defaultdict(list)
            for address_id, fingerprint_id in cur.fetchall():
                address_fingerprints[int(address_id)].append(str(fingerprint_id))

    return dict(number_to_addresses), dict(address_fingerprints)


def _photos(photo_ids: list[str]) -> list[dict[str, Any]]:
    if not photo_ids:
        return []

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT p.photo_id, p.source_path, p.filename, p.taken_at,
                       pp.plate_number
                FROM public.photos AS p
                LEFT JOIN public.photo_plate AS pp ON pp.photo_id = p.photo_id
                WHERE p.photo_id = ANY(%s)
                """,
                (photo_ids,),
            )
            return [
                {
                    "photo_id": str(row[0]),
                    "source_path": str(row[1] or ""),
                    "filename": str(row[2]) if row[2] is not None else None,
                    "taken_at": row[3],
                    "plate_number": str(row[4]) if row[4] is not None else None,
                }
                for row in cur.fetchall()
            ]


def _neighbor_items(photos: list[dict[str, Any]]) -> list[Any]:
    """
    Соседи по папке/дате из всей базы (вне выбранной выборки).

    В прогоне photo_ids могут быть только несколько кадров серии: соседи с
    корректно прочитанным номером уже пропущены number-first и в выборку не
    попали. Без них ``plate_series_corrections`` не видит серию и не переносит
    номер на кадр с потерянным/шумным номером.
    """

    dirs = sorted(
        {
            os.path.dirname(str(photo["source_path"]))
            for photo in photos
            if photo.get("source_path") and photo.get("taken_at") is not None
        }
    )
    dates = sorted(
        {
            photo["taken_at"].date()
            for photo in photos
            if photo.get("source_path") and photo.get("taken_at") is not None
        }
    )
    if not dirs or not dates:
        return []

    known_ids = {str(photo["photo_id"]) for photo in photos}
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT p.photo_id, p.taken_at, p.source_path, p.filename,
                       pp.plate_number
                FROM public.photos AS p
                JOIN public.photo_plate AS pp ON pp.photo_id = p.photo_id
                WHERE pp.plate_number IS NOT NULL
                  AND p.taken_at IS NOT NULL
                  AND p.taken_at::date = ANY(%s::date[])
                  AND regexp_replace(p.source_path, '/[^/]+$', '')
                      = ANY(%s::text[])
                """,
                (dates, dirs),
            )
            rows = cur.fetchall()

    neighbors: list[Any] = []
    for row in rows:
        photo_id, taken_at, source_path, filename, plate_number = row
        if str(photo_id) in known_ids:
            continue
        neighbors.append(
            {
                "photo_id": str(photo_id),
                "source_path": str(source_path or ""),
                "filename": str(filename) if filename is not None else None,
                "taken_at": taken_at,
                "plate_number": str(plate_number) if plate_number is not None else None,
            }
        )
    return neighbors


def _latest_finals(photo_ids: list[str]) -> dict[str, str | None]:
    if not photo_ids:
        return {}

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT DISTINCT ON (photo_id) photo_id,
                       COALESCE(hybrid_verdict_id, hybrid_final_id)
                FROM public.hybrid_results
                WHERE status = 'DONE' AND photo_id = ANY(%s)
                ORDER BY photo_id, finished_at DESC NULLS LAST,
                         hybrid_run_id DESC
                """,
                (photo_ids,),
            )
            return {
                str(pid): (str(fp) if fp is not None else None)
                for pid, fp in cur.fetchall()
            }


def _screen_fingerprints() -> set[str]:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT af.fingerprint_id
                FROM public.address_fingerprints AS af
                JOIN public.address_directory AS ad
                  ON ad.address_id = af.address_id
                WHERE coalesce(ad.scope, '') = 'screens'
                   OR coalesce(ad.panel_group, '') = 'screens'
                """
            )
            return {str(row[0]) for row in cur.fetchall()}


def _screen_address_ids() -> set[int]:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT address_id
                FROM public.address_directory
                WHERE coalesce(scope, '') = 'screens'
                   OR coalesce(panel_group, '') = 'screens'
                """
            )
            return {int(row[0]) for row in cur.fetchall()}


def _existing_overrides(photo_ids: list[str]) -> dict[str, dict[str, Any]]:
    if not photo_ids:
        return {}

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT photo_id, address_id, source
                FROM public.photo_address_overrides
                WHERE photo_id = ANY(%s)
                """,
                (photo_ids,),
            )
            return {
                str(photo_id): {
                    "address_id": int(address_id),
                    "source": str(source or "manual"),
                }
                for photo_id, address_id, source in cur.fetchall()
            }


def build_plan(
    photo_ids: Iterable[str],
    *,
    apply_series: bool = True,
) -> NumberFirstPlan:
    """Split photos into "resolved by number" and "needs DINO"."""

    ids = [str(photo_id) for photo_id in dict.fromkeys(photo_ids)]
    plan = NumberFirstPlan()
    if not ids:
        return plan

    number_to_addresses, address_fingerprints = _address_maps()

    photos = _photos(ids)
    by_id = {photo["photo_id"]: photo for photo in photos}

    corrections: dict[str, str] = {}
    if apply_series:
        def _series_item(photo: dict[str, Any]) -> Any:
            number = photo["plate_number"]
            owners = (
                tuple(sorted(number_to_addresses.get(str(number), set())))
                if number
                else ()
            )
            return SimpleNamespace(
                photo_id=photo["photo_id"],
                taken_at=photo["taken_at"],
                source_dir=(
                    os.path.dirname(photo["source_path"])
                    if photo["source_path"]
                    else None
                ),
                filename=photo.get("filename"),
                plate_number=number,
                plate_address_ids=owners,
            )

        items = [_series_item(photo) for photo in photos]
        # Соседи из БД: в выборке прогона могут быть только проблемные кадры
        # серии, а пронумерованные соседи уже пропущены number-first.
        try:
            neighbor_photos = _neighbor_items(photos)
        except Exception:  # noqa: BLE001 — без соседей серия работает как раньше
            neighbor_photos = []
        series_items = items + [_series_item(photo) for photo in neighbor_photos]
        corrections = plate_series_corrections(
            series_items,
            known_plates=set(number_to_addresses),
        )
        # Переносим только на выбранные фото: соседи уже разрешены.
        selected_ids = set(ids)
        corrections = {
            photo_id: number
            for photo_id, number in corrections.items()
            if photo_id in selected_ids
        }

    latest = _latest_finals(ids)
    screen_fps = _screen_fingerprints()
    screen_addresses = _screen_address_ids()
    existing = _existing_overrides(ids)

    for photo_id in ids:
        photo = by_id.get(photo_id)
        if photo is None:
            plan.modes[MODE_NO_NUMBER] += 1
            plan.dino_ids.append(photo_id)
            continue

        number = corrections.get(photo_id, photo["plate_number"])
        owners = (
            tuple(sorted(number_to_addresses.get(str(number), set())))
            if number
            else ()
        )
        fingerprints = tuple(
            fingerprint_id
            for address_id in owners
            for fingerprint_id in address_fingerprints.get(address_id, [])
        )

        if not number:
            mode = MODE_NO_NUMBER
        elif not owners:
            mode = MODE_UNKNOWN
        elif not fingerprints:
            mode = MODE_ZERO_FP
        elif len(owners) == 1:
            mode = MODE_SKIP
        elif len(owners) == 2:
            mode = MODE_FILTERED_2
        else:
            mode = MODE_FILTERED_3PLUS

        plan.modes[mode] += 1

        # zero_fp с единственным владельцем: слепка нет, DINO выбирать не из
        # чего — номер решает сам (тот же screen-guard, что у skip ниже).
        if mode == MODE_SKIP or (mode == MODE_ZERO_FP and len(owners) == 1):
            final_fp = latest.get(photo_id)
            screen_final = bool(final_fp) and str(final_fp) in screen_fps
            owner_id = int(owners[0])
            owner_is_screen = owner_id in screen_addresses
            # Block only the dangerous case: a screen-final photo would be
            # pulled into a non-screen owner by number. Same-class cases are
            # safe (one owner, number is authoritative).
            if not (screen_final and not owner_is_screen):
                if number:
                    plan.numbers[photo_id] = str(number)
                current = existing.get(photo_id)
                if current is None:
                    plan.assignments[photo_id] = owner_id
                elif current.get("source") == "numbering":
                    # Автоматический override прошлого прогона: если номер
                    # теперь ведёт к другому владельцу — перепривязываем.
                    # Ручные (`manual`) и `legacy` правки не трогаем.
                    if int(current.get("address_id")) != owner_id:
                        plan.assignments[photo_id] = owner_id
                continue

        plan.dino_ids.append(photo_id)

    return plan


def apply_overrides(plan: NumberFirstPlan) -> int:
    """Write automatic `numbering` overrides for resolved photos.

    Новые строки вставляются; устаревшая автоматическая строка
    (`source='numbering'`) перепривязывается к актуальному владельцу номера.
    Ручные (`manual`) и `legacy` строки не перезаписываются.
    """

    if not plan.assignments:
        return 0

    photo_ids = list(plan.assignments)
    address_ids = [int(plan.assignments[photo_id]) for photo_id in photo_ids]
    numbers = [plan.numbers.get(photo_id) for photo_id in photo_ids]

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.photo_address_overrides AS o
                    (photo_id, address_id, source, plate_number)
                SELECT photo_id, address_id, 'numbering', plate_number
                FROM unnest(%s::text[], %s::int[], %s::text[])
                     AS t(photo_id, address_id, plate_number)
                ON CONFLICT (photo_id) DO UPDATE
                SET address_id = EXCLUDED.address_id,
                    plate_number = EXCLUDED.plate_number,
                    updated_at = CURRENT_TIMESTAMP
                WHERE o.source = 'numbering'
                """,
                (photo_ids, address_ids, numbers),
            )
            return int(cur.rowcount)

"""Read-only per-bin consistency scanner.

Checks whether recognized plate numbers and their mapped address names agree
with the address bin assigned to each photo. No pipeline stage is re-run.
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from typing import Any, Iterable

from app.ingest.database import get_connection


# --------------------------------------------------------------------------
# Pure aggregation (tests do not need PostgreSQL).
# --------------------------------------------------------------------------

def _pct(numerator: int, denominator: int) -> float | None:
    return round(100.0 * numerator / denominator, 2) if denominator else None


def _norm_name(value: str | None) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip()).casefold()


def aggregate_bin_cases(cases: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group per-photo checks by bin and calculate matching percentages."""
    groups: dict[tuple[int | None, str], list[dict[str, Any]]] = defaultdict(list)

    for case in cases:
        address_id = case.get("bin_id", case.get("address_id"))
        key_id = int(address_id) if address_id is not None else None
        bin_name = str(case.get("bin_name") or case.get("bin") or "(unknown)")
        groups[(key_id, bin_name)].append(case)

    result: list[dict[str, Any]] = []

    for (address_id, bin_name), rows in groups.items():
        checked = len(rows)
        with_billboard = sum(1 for row in rows if row.get("has_billboard"))
        with_number = sum(1 for row in rows if row.get("has_number"))
        number_in_pool = sum(1 for row in rows if row.get("number_in_pool"))
        number_matches_bin = sum(1 for row in rows if row.get("number_matches_bin"))
        name_matches_bin = sum(1 for row in rows if row.get("name_matches_bin"))
        mismatch = sum(1 for row in rows if row.get("reason") == "number_mismatch")
        not_in_pool = sum(1 for row in rows if row.get("reason") == "number_not_in_pool")
        unmapped = sum(1 for row in rows if row.get("reason") == "number_unmapped")
        no_number = sum(1 for row in rows if row.get("reason") == "no_number")
        review = sum(1 for row in rows if row.get("review"))
        failed = sum(1 for row in rows if row.get("failed"))
        skipped = sum(1 for row in rows if row.get("skipped"))
        running = sum(1 for row in rows if row.get("running"))
        margin_small = sum(1 for row in rows if row.get("margin_small_candidate2"))
        disputed = sum(1 for row in rows if row.get("reasons"))

        confusion: Counter[str] = Counter()
        for row in rows:
            if row.get("reason") == "number_mismatch":
                confused_name = str(row.get("mapped_name") or "(unknown mapped address)")
                confusion[confused_name] += 1

        total_confusion = sum(confusion.values())
        confused_with = [
            {
                "name": name,
                "count": count,
                "pct_of_checked": _pct(count, checked),
                "pct_of_errors": _pct(count, total_confusion),
            }
            for name, count in confusion.most_common(15)
        ]

        reasons = Counter(
            reason
            for row in rows
            for reason in (row.get("reasons") or ([row["reason"]] if row.get("reason") else []))
        )

        result.append(
            {
                "address_id": address_id,
                "bin_id": address_id,
                "name": bin_name,
                "bin_name": bin_name,
                "total": checked,
                "checked": checked,
                "with_billboard": with_billboard,
                "with_number": with_number,
                "number_in_pool": number_in_pool,
                "number_matches_bin": number_matches_bin,
                "matching": number_matches_bin,
                "name_matches_bin": name_matches_bin,
                "mismatch": mismatch,
                "number_mismatch": mismatch,
                "not_in_pool": not_in_pool,
                "number_not_in_pool": not_in_pool,
                "unmapped": unmapped,
                "number_unmapped": unmapped,
                "no_number": no_number,
                "review": review,
                "failed": failed,
                "skipped": skipped,
                "running": running,
                "margin_small_candidate2": margin_small,
                "disputed": disputed,
                "reasons": dict(reasons.most_common()),
                "match_pct": _pct(number_matches_bin, checked),
                "match_pct_of_total": _pct(number_matches_bin, checked),
                "match_pct_of_checked": _pct(number_matches_bin, checked),
                "match_pct_of_with_number": _pct(number_matches_bin, with_number),
                "match_pct_of_number_in_pool": _pct(number_matches_bin, number_in_pool),
                "name_match_pct": _pct(name_matches_bin, checked),
                "confused_with": confused_with,
            }
        )

    return result


# --------------------------------------------------------------------------
# PostgreSQL read-only scan.
# --------------------------------------------------------------------------

def _photo_cases() -> list[dict[str, Any]]:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT address_id,simple_address,legal_address,number,active,scope
                FROM public.address_directory
                WHERE active
                """
            )
            address_rows = cur.fetchall()
            cur.execute(
                """
                SELECT af.fingerprint_id,af.address_id
                FROM public.address_fingerprints af
                JOIN public.fingerprints f ON f.fingerprint_id=af.fingerprint_id AND f.active
                WHERE af.active
                """
            )
            fp_rows = cur.fetchall()

    address_by_id = {
        int(address_id): {
            "address_id": int(address_id),
            "simple_address": simple,
            "legal_address": legal,
            "number": number,
            "scope": scope,
            "bin_name": str(simple or legal or address_id),
        }
        for address_id, simple, legal, number, _active, scope in address_rows
    }
    number_owners: dict[str, set[int]] = defaultdict(set)
    for _address_id, simple, legal, number, _active, _scope in address_rows:
        _ = simple, legal
        if number is not None and str(number).strip():
            number_owners[str(number).strip()].add(int(_address_id))

    # Names for DINO / HYBRID / confusion fields.
    fp_names: dict[str, str] = {}
    for fingerprint_id, address_id in fp_rows:
        address = address_by_id.get(int(address_id))
        if address:
            fp_names[str(fingerprint_id)] = address["bin_name"]

    def address_name(address_id: int | None) -> str | None:
        if address_id is None:
            return None
        address = address_by_id.get(int(address_id))
        return address["bin_name"] if address else None

    def fp_name(fp: str | None) -> str | None:
        if not fp:
            return None
        return fp_names.get(str(fp), str(fp))

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                WITH latest AS (
                    SELECT DISTINCT ON (h.photo_id)
                           h.photo_id,
                           h.hybrid_original_id,
                           h.hybrid_final_id,
                           h.hybrid_changed,
                           h.hybrid_margin,
                           h.hybrid_neighbors,
                           h.dino_run_id
                    FROM public.hybrid_results h
                    WHERE h.status='DONE'
                    ORDER BY h.photo_id,h.finished_at DESC NULLS LAST,h.hybrid_run_id DESC
                ),
                amap AS (
                    SELECT fingerprint_id,min(address_id) AS address_id
                    FROM public.address_fingerprints
                    WHERE active
                    GROUP BY fingerprint_id
                ),
                photo_address AS (
                    SELECT p.photo_id,p.filename,p.source_path,
                           pp.plate_number,pp.plate_confidence,
                           l.hybrid_original_id,l.hybrid_final_id,
                           l.hybrid_changed,l.hybrid_margin,l.hybrid_neighbors,
                           dino.dino_best_id,
                           COALESCE(ov.address_id,m.address_id) AS address_id,
                           CASE
                               WHEN ov.address_id IS NOT NULL THEN 'override'
                               WHEN m.address_id IS NOT NULL THEN 'hybrid'
                               ELSE 'none'
                           END AS address_source,
                           EXISTS (
                               SELECT 1 FROM public.photo_regions pr_billboard
                               WHERE pr_billboard.photo_id=p.photo_id AND pr_billboard.kind='billboard'
                           ) AS has_billboard,
                           EXISTS (
                               SELECT 1 FROM public.photo_regions pr_review
                               WHERE pr_review.photo_id=p.photo_id
                                 AND pr_review.kind='billboard'
                                 AND pr_review.plate_status='REVIEW'
                           ) AS review,
                           EXISTS (
                               SELECT 1 FROM public.photo_regions pr_failed
                               WHERE pr_failed.photo_id=p.photo_id
                                 AND pr_failed.kind='billboard'
                                 AND (
                                     pr_failed.plate_status='FAILED'
                                     OR pr_failed.plate_attempt_status='FAILED'
                                 )
                           ) AS failed,
                           EXISTS (
                               SELECT 1 FROM public.photo_regions pr_skipped
                               WHERE pr_skipped.photo_id=p.photo_id
                                 AND pr_skipped.kind='billboard'
                                 AND (
                                     pr_skipped.plate_status='SKIPPED'
                                     OR pr_skipped.plate_attempt_status='SKIPPED'
                                 )
                           ) AS skipped,
                           EXISTS (
                               SELECT 1 FROM public.photo_regions pr_running
                               WHERE pr_running.photo_id=p.photo_id
                                 AND pr_running.kind='billboard'
                                 AND (
                                     pr_running.plate_status='RUNNING'
                                     OR pr_running.plate_attempt_status='RUNNING'
                                 )
                           ) AS running
                    FROM public.photos p
                    LEFT JOIN latest l ON l.photo_id=p.photo_id
                    LEFT JOIN public.photo_plate pp ON pp.photo_id=p.photo_id
                    LEFT JOIN public.dino_runs dino ON dino.run_id=l.dino_run_id
                    LEFT JOIN public.photo_address_overrides ov ON ov.photo_id=p.photo_id
                    LEFT JOIN amap m ON m.fingerprint_id=l.hybrid_final_id
                )
                SELECT * FROM photo_address
                """
            )
            rows = cur.fetchall()
            columns = [desc.name for desc in cur.description]

    cases: list[dict[str, Any]] = []

    for raw_row in rows:
        row = dict(zip(columns, raw_row))
        photo_id = str(row["photo_id"])
        address_id = int(row["address_id"]) if row.get("address_id") is not None else None
        address = address_by_id.get(address_id) if address_id is not None else None
        bin_name = address["bin_name"] if address else "(unknown bin)"

        raw_plate_number = row.get("plate_number")
        plate_number = str(raw_plate_number).strip() if raw_plate_number else None
        has_number = bool(plate_number)
        owners = number_owners.get(plate_number or "", set())
        number_in_pool = bool(owners)
        number_matches_bin = bool(address_id is not None and address_id in owners)

        mapped_address_ids = sorted(owners)
        mapped_names = [address_name(owner_id) or "" for owner_id in mapped_address_ids]
        mapped_name = " = ".join(name for name in mapped_names if name) or None
        normalized_bin_name = _norm_name(bin_name)
        name_matches_bin = bool(
            mapped_names
            and any(_norm_name(name) == normalized_bin_name for name in mapped_names)
        )

        reasons: list[str] = []
        if not has_number:
            if bool(row.get("review")):
                reasons.append("review")
            elif bool(row.get("has_billboard")):
                reasons.append("no_number")
            else:
                reasons.append("no_billboard")
        elif not number_in_pool:
            reasons.append("number_not_in_pool")
        elif address_id is None:
            reasons.append("number_unmapped")
        elif not number_matches_bin:
            reasons.append("number_mismatch")

        if bool(row.get("failed")):
            reasons.append("failed")
        if bool(row.get("skipped")):
            reasons.append("skipped")
        if bool(row.get("running")):
            reasons.append("running")

        margin_small_candidate2 = "margin_small_candidate2" in str(row.get("hybrid_neighbors") or "")

        reason = next(
            (
                reason_name
                for reason_name in ("number_mismatch", "number_not_in_pool", "number_unmapped", "no_number")
                if reason_name in reasons
            ),
            reasons[0] if reasons else None,
        )

        cases.append(
            {
                "photo_id": photo_id,
                "filename": row.get("filename"),
                "source_path": row.get("source_path"),
                "bin_id": address_id,
                "address_id": address_id,
                "bin_name": bin_name,
                "bin": bin_name,
                "address_source": row.get("address_source"),
                "DINO": fp_name(row.get("dino_best_id")),
                "DINO_name": fp_name(row.get("dino_best_id")),
                "HYBRID_original": fp_name(row.get("hybrid_original_id")),
                "HYBRID_original_name": fp_name(row.get("hybrid_original_id")),
                "HYBRID": fp_name(row.get("hybrid_final_id")),
                "HYBRID_final": fp_name(row.get("hybrid_final_id")),
                "HYBRID_final_name": fp_name(row.get("hybrid_final_id")),
                "HYBRID_changed": bool(row.get("hybrid_changed")),
                "margin": float(row["hybrid_margin"]) if row.get("hybrid_margin") is not None else None,
                "plate_number": plate_number,
                "plate_confidence": float(row["plate_confidence"]) if row.get("plate_confidence") is not None else None,
                "has_billboard": bool(row.get("has_billboard")),
                "has_number": has_number,
                "number_in_pool": number_in_pool,
                "number_matches_bin": number_matches_bin,
                "name_matches_bin": name_matches_bin,
                "mapped_address_id": mapped_address_ids,
                "mapped_address_name": mapped_name,
                "mapped_name": mapped_name,
                "plate_address_name": mapped_name,
                "review": bool(row.get("review")),
                "failed": bool(row.get("failed")),
                "skipped": bool(row.get("skipped")),
                "running": bool(row.get("running")),
                "margin_small_candidate2": margin_small_candidate2,
                "reason": reason,
                "reasons": reasons,
            }
        )

    return cases


def scan_bins(
    *,
    bin_id: int | None = None,
    include_zero: bool = False,
) -> dict[str, Any]:
    """Return global + per-bin matching percentages and confusion for bins."""
    all_cases = _photo_cases()
    checked_cases = [case for case in all_cases if case.get("bin_id") is not None]

    # Include every active address directory row, not only rows with photos.
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT address_id,simple_address,legal_address,number,scope,panel_group
                FROM public.address_directory WHERE active ORDER BY address_id
                """
            )
            directory_rows = cur.fetchall()

    cases_by_bin: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for case in checked_cases:
        cases_by_bin[int(case["bin_id"])].append(case)

    per_bin: list[dict[str, Any]] = []
    for address_id, simple, legal, number, scope, panel_group in directory_rows:
        address_id = int(address_id)
        if bin_id is not None and address_id != bin_id:
            continue
        bin_name = str(simple or legal or address_id)
        # aggregate_bin_cases groups; inject empty bins separately.
        bin_rows = cases_by_bin.get(address_id, [])
        if bin_rows:
            aggregated = aggregate_bin_cases(bin_rows)[0]
        else:
            aggregated = {
                "address_id": address_id,
                "bin_id": address_id,
                "name": bin_name,
                "bin_name": bin_name,
                "total": 0,
                "checked": 0,
                "with_billboard": 0,
                "with_number": 0,
                "number_in_pool": 0,
                "number_matches_bin": 0,
                "matching": 0,
                "name_matches_bin": 0,
                "mismatch": 0,
                "number_mismatch": 0,
                "not_in_pool": 0,
                "number_not_in_pool": 0,
                "unmapped": 0,
                "number_unmapped": 0,
                "no_number": 0,
                "review": 0,
                "failed": 0,
                "skipped": 0,
                "running": 0,
                "margin_small_candidate2": 0,
                "disputed": 0,
                "reasons": {},
                "confused_with": [],
                "match_pct": None,
                "match_pct_of_total": None,
                "match_pct_of_checked": None,
                "match_pct_of_with_number": None,
                "match_pct_of_number_in_pool": None,
                "name_match_pct": None,
            }
        aggregated.update(
            {
                "address_id": address_id,
                "bin_id": address_id,
                "name": bin_name,
                "bin_name": bin_name,
                "simple_address": simple,
                "legal_address": legal,
                "number": number,
                "scope": scope,
                "panel_group": panel_group,
            }
        )
        per_bin.append(aggregated)

    per_bin.sort(
        key=lambda row: (
            row.get("match_pct") is None,
            -(row.get("match_pct") or 0.0),
            -int(row.get("checked") or 0),
            str(row.get("bin_name") or "").casefold(),
        )
    )

    unresolved_cases = [case for case in all_cases if case.get("bin_id") is None]
    total_checked = len(all_cases)
    total_match = sum(1 for case in all_cases if case.get("number_matches_bin"))

    return {
        "scan": "scan_bins",
        "read_only": True,
        "full_recheck": False,
        "photos_checked": total_checked,
        "photos_in_bins": len(checked_cases),
        "unresolved_or_no_bin": len(unresolved_cases),
        "total": total_checked,
        "with_number": sum(1 for case in all_cases if case.get("has_number")),
        "number_in_pool": sum(1 for case in all_cases if case.get("number_in_pool")),
        "number_matches_bin": total_match,
        "matching": total_match,
        "mismatch": sum(1 for case in checked_cases if case.get("reason") == "number_mismatch"),
        "not_in_pool": sum(1 for case in all_cases if case.get("reason") == "number_not_in_pool"),
        "unmapped": sum(1 for case in checked_cases if case.get("reason") == "number_unmapped"),
        "no_number": sum(1 for case in all_cases if case.get("reason") == "no_number"),
        "review": sum(1 for case in all_cases if case.get("review")),
        "match_pct": _pct(total_match, total_checked),
        "match_pct_of_checked": _pct(total_match, total_checked),
        "match_pct_of_with_number": _pct(total_match, sum(1 for case in all_cases if case.get("has_number"))),
        "match_pct_of_number_in_pool": _pct(total_match, sum(1 for case in all_cases if case.get("number_in_pool"))),
        "name_matches_bin": sum(1 for case in all_cases if case.get("name_matches_bin")),
        "name_match_pct": _pct(sum(1 for case in all_cases if case.get("name_matches_bin")), total_checked),
        "bins": per_bin,
        "disputed_cases": [
            case
            for case in all_cases
            if case.get("reasons")
            and any(
                reason in case.get("reasons", [])
                for reason in ("number_mismatch", "number_not_in_pool", "number_unmapped", "no_number", "review")
            )
        ],
    }


def render_markdown(report: dict[str, Any], *, top_confusions: int = 10, include_zero: bool = False) -> str:
    """Render percentage matching + confused addresses for each bin."""
    lines = [
        "# Scan bins",
        "",
        "Read-only. **number + mapped name + bin name matching.**",
        "",
        "## Global",
        "",
    ]
    global_keys = [
        "photos_checked",
        "photos_in_bins",
        "unresolved_or_no_bin",
        "with_number",
        "number_in_pool",
        "number_matches_bin",
        "name_matches_bin",
        "mismatch",
        "not_in_pool",
        "unmapped",
        "no_number",
        "review",
        "match_pct",
        "match_pct_of_with_number",
        "match_pct_of_number_in_pool",
        "name_match_pct",
    ]
    for key in global_keys:
        lines.append(f"- `{key}`: **{report.get(key)}**")
    lines.extend(["", "## Per bin", ""])

    headers = [
        "bin",
        "checked",
        "with number",
        "number in pool",
        "number matches bin",
        "name matches bin",
        "mismatch",
        "not in pool",
        "no number",
        "review",
        "match %",
        "% of numbered",
        "% of pool",
        "name match %",
    ]
    lines.append("| " + " | ".join(headers) + " |")
    lines.append("|" + "|".join(["---"] * len(headers)) + "|")

    bins = report.get("bins") or []
    for row in bins:
        checked = int(row.get("checked") or 0)
        if checked == 0 and not include_zero:
            continue
        cells = [
            row.get("bin_name"),
            checked,
            row.get("with_number"),
            row.get("number_in_pool"),
            row.get("number_matches_bin"),
            row.get("name_matches_bin"),
            row.get("mismatch"),
            row.get("not_in_pool"),
            row.get("no_number"),
            row.get("review"),
            row.get("match_pct"),
            row.get("match_pct_of_with_number"),
            row.get("match_pct_of_number_in_pool"),
            row.get("name_match_pct"),
        ]
        lines.append("| " + " | ".join("" if value is None else str(value).replace("|", "\\|") for value in cells) + " |")

    lines.extend(["", "## Confused addresses per bin", ""])
    printed = 0
    for row in bins:
        confused = (row.get("confused_with") or [])[:top_confusions]
        if not confused:
            continue
        lines.extend(["", f"### {row.get('bin_name')}", ""])
        lines.append("| confused mapped address | count | % checked | % errors |")
        lines.append("|---|---:|---:|---:|")
        for item in confused:
            lines.append(
                f"| {str(item['name']).replace('|', '\\|')} | {item['count']} | "
                f"{item.get('pct_of_checked')} | {item.get('pct_of_errors')} |"
            )
        printed += 1
    if not printed:
        lines.append("(нет `number_mismatch` cases)")

    return "\n".join(lines)


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Read-only scan address bins for plate-number + mapped-name + bin matching.")
    parser.add_argument("--json", action="store_true", help="Print JSON instead of Markdown")
    parser.add_argument("--bin-id", type=int, default=None)
    parser.add_argument("--include-zero", action="store_true")
    parser.add_argument("--top-confusions", type=int, default=10)
    args = parser.parse_args()

    report = scan_bins(bin_id=args.bin_id, include_zero=args.include_zero)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_markdown(report, top_confusions=max(1, args.top_confusions), include_zero=args.include_zero))


if __name__ == "__main__":
    main()

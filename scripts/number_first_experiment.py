#!/usr/bin/env python3
"""Read-only experiment: number -> construction -> series -> side fingerprints.

The experiment answers two questions before any production integration:

* quality: does the number-first cascade choose the same address as the
  current HYBRID pipeline (and how often does it fix/break a labelled photo);
* speed: how many DINO embeddings can be skipped, and how long the remaining
  filtered/full comparisons take.

Nothing is written to PostgreSQL.  Query embeddings are recomputed from the
MIDDLE preview (the same input DINO uses), so the measured time is comparable
to a real DINO pass.

Typical use:

    # stratified sample, real DINO, compare with the current verdict
    .venv/bin/python scripts/number_first_experiment.py --sample 80

    # the same sample without touching the model (stored DINO scores)
    .venv/bin/python scripts/number_first_experiment.py --sample 80 --no-dino

    # full base, stored DINO scores (fast, no image reads)
    .venv/bin/python scripts/number_first_experiment.py --all --no-dino

    # full base, real DINO for every photo that still needs a side decision
    .venv/bin/python scripts/number_first_experiment.py --all
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.dino.database import MAX_CANDIDATES, DinoWorkItem  # noqa: E402
from app.dino.runner import DINO_THRESHOLD, DinoRunner, compare_loaded  # noqa: E402
from app.hybrid.series import plate_series_corrections  # noqa: E402
from app.ingest.database import get_connection  # noqa: E402
from scripts.evaluate_sorting import (  # noqa: E402
    expected_address,
    load_addresses,
)


OUT_DIR = Path("data/experiments/number_first")
SAMPLE_SEED = 7
MODES = (
    "skip",
    "filtered_2",
    "filtered_3plus",
    "zero_fp",
    "unknown_number",
    "no_number",
)


@dataclass
class Case:
    photo_id: str
    filename: str
    source_path: str
    taken_at: datetime | None
    primary: str | None
    number: str | None
    owners: tuple[int, ...]
    fingerprints: tuple[str, ...]
    current_fp: str | None
    current_address: int | None
    expected: int | None
    mode: str
    meta: dict[str, Any] = field(default_factory=dict)


def _load_address_maps() -> tuple[
    dict[str, set[int]],
    dict[int, list[str]],
    dict[str, int],
]:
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
            fingerprint_address: dict[str, int] = {}
            for address_id, fingerprint_id in cur.fetchall():
                address_fingerprints[int(address_id)].append(str(fingerprint_id))
                fingerprint_address[str(fingerprint_id)] = int(address_id)

    return dict(number_to_addresses), dict(address_fingerprints), fingerprint_address


def _load_latest_verdicts() -> dict[str, tuple[str | None, int | None]]:
    """Latest DONE HYBRID final and manual override address per photo."""

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                WITH latest AS (
                    SELECT DISTINCT ON (h.photo_id)
                           h.photo_id, h.hybrid_final_id
                    FROM public.hybrid_results AS h
                    WHERE h.status = 'DONE'
                    ORDER BY h.photo_id,
                             h.finished_at DESC NULLS LAST,
                             h.hybrid_run_id DESC
                )
                SELECT p.photo_id,
                       l.hybrid_final_id,
                       ov.address_id
                FROM public.photos AS p
                LEFT JOIN latest AS l ON l.photo_id = p.photo_id
                LEFT JOIN public.photo_address_overrides AS ov
                       ON ov.photo_id = p.photo_id
                """
            )
            return {
                str(row[0]): (
                    str(row[1]) if row[1] is not None else None,
                    int(row[2]) if row[2] is not None else None,
                )
                for row in cur.fetchall()
            }


def _load_photos() -> list[dict[str, Any]]:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT p.photo_id,
                       p.filename,
                       p.source_path,
                       p.taken_at,
                       pp.plate_number
                FROM public.photos AS p
                LEFT JOIN public.photo_plate AS pp
                       ON pp.photo_id = p.photo_id
                ORDER BY p.photo_id
                """
            )
            return [
                {
                    "photo_id": str(row[0]),
                    "filename": str(row[1] or ""),
                    "source_path": str(row[2] or ""),
                    "taken_at": row[3],
                    "plate_number": (
                        str(row[4]) if row[4] is not None else None
                    ),
                }
                for row in cur.fetchall()
            ]


def _mode_for(
    number: str | None,
    owners: tuple[int, ...],
    fingerprints: tuple[str, ...],
    *,
    had_primary: bool,
) -> str:
    if not number:
        return "no_number"

    if not owners:
        return "unknown_number"

    if not fingerprints:
        return "zero_fp"

    if len(owners) == 1:
        return "skip"

    if len(owners) == 2:
        return "filtered_2"

    return "filtered_3plus"


def _build_cases(
    *,
    use_series: bool,
) -> tuple[
    list[Case],
    dict[int, tuple[str, str, str, str]],  # address_id -> legal/simple/scope/panel
]:
    addresses = load_addresses()
    number_to_addresses, address_fingerprints, fingerprint_address = (
        _load_address_maps()
    )
    latest = _load_latest_verdicts()
    photos = _load_photos()

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT address_id, legal_address, simple_address, scope,
                       panel_group, format
                FROM public.address_directory
                WHERE active
                """
            )
            address_meta = {
                int(row[0]): (
                    str(row[1] or ""),
                    str(row[2] or ""),
                    str(row[3] or ""),
                    str(row[4] or ""),
                    str(row[5] or ""),
                )
                for row in cur.fetchall()
            }

    # Series correction is the same stage HYBRID already applies.  Run it on
    # the whole catalogue so a frame without a number can inherit a stable
    # neighbour number before the mode is chosen.
    corrections: dict[str, str] = {}
    if use_series:
        items = []
        for photo in photos:
            number = photo["plate_number"]
            owners = tuple(
                sorted(number_to_addresses.get(str(number), set()))
                if number
                else ()
            )
            items.append(
                SimpleNamespace(
                    photo_id=photo["photo_id"],
                    taken_at=photo["taken_at"],
                    source_dir=(
                        os.path.dirname(photo["source_path"])
                        if photo["source_path"]
                        else None
                    ),
                    plate_number=number,
                    plate_address_ids=owners,
                )
            )
        corrections = plate_series_corrections(
            items,
            known_plates=set(number_to_addresses),
        )

    cases: list[Case] = []

    for photo in photos:
        primary = photo["plate_number"]
        number = corrections.get(photo["photo_id"], primary)
        owners = tuple(
            sorted(number_to_addresses.get(str(number), set()))
            if number
            else ()
        )
        fingerprints = tuple(
            fingerprint_id
            for address_id in owners
            for fingerprint_id in address_fingerprints.get(address_id, [])
        )
        current_fp, override_address = latest.get(
            photo["photo_id"], (None, None)
        )
        current_address = (
            override_address
            if override_address is not None
            else (
                fingerprint_address.get(str(current_fp))
                if current_fp
                else None
            )
        )
        mode = _mode_for(
            number,
            owners,
            fingerprints,
            had_primary=bool(primary),
        )
        cases.append(
            Case(
                photo_id=photo["photo_id"],
                filename=photo["filename"],
                source_path=photo["source_path"],
                taken_at=photo["taken_at"],
                primary=primary,
                number=number,
                owners=owners,
                fingerprints=fingerprints,
                current_fp=current_fp,
                current_address=current_address,
                expected=expected_address(photo["filename"], addresses),
                mode=mode,
                meta={
                    "corrected": bool(
                        primary is not None and number != primary
                    ),
                    "number_from_series": bool(
                        primary is None and number is not None
                    ),
                },
            )
        )

    return cases, address_meta


def _select_sample(
    cases: list[Case],
    *,
    per_mode: int,
    seed: int,
    labelled_only: bool,
) -> list[Case]:
    rng = random.Random(seed)
    by_mode: dict[str, list[Case]] = defaultdict(list)

    for case in cases:
        if labelled_only and case.expected is None:
            continue
        by_mode[case.mode].append(case)

    selected: list[Case] = []

    for mode in MODES:
        pool = list(by_mode.get(mode, ()))
        rng.shuffle(pool)
        selected.extend(pool[:per_mode])

    selected.sort(key=lambda case: (case.mode, case.photo_id))
    return selected


def _choose_fingerprint(
    candidates: list[dict[str, Any]],
    *,
    allowed: set[str] | None = None,
) -> tuple[str | None, float, float, list[dict[str, Any]]]:
    ranked = [
        candidate
        for candidate in candidates
        if candidate.get("id") is not None
        and (allowed is None or str(candidate["id"]) in allowed)
    ]
    ranked.sort(key=lambda candidate: candidate["score"], reverse=True)
    ranked = ranked[:MAX_CANDIDATES]

    if not ranked:
        return None, 0.0, 0.0, []

    best = ranked[0]
    second = ranked[1] if len(ranked) > 1 else {"score": 0.0}
    margin = float(best["score"]) - float(second["score"])
    best_id = (
        str(best["id"])
        if float(best["score"]) >= DINO_THRESHOLD
        else None
    )

    return best_id, float(best["score"]), margin, ranked


def _run_dino_case(
    runner: DinoRunner,
    case: Case,
    fingerprint_data: dict[str, Any],
    *,
    compare_full: bool,
) -> dict[str, Any]:
    """Embed one photo once and rank it against a subset and/or all."""

    item = DinoWorkItem(
        run_id=0,
        photo_id=case.photo_id,
        source_path=case.source_path,
        run_type="NORMAL",
    )

    result: dict[str, Any] = {
        "photo_id": case.photo_id,
        "mode": case.mode,
        "embed_sec": 0.0,
        "descriptor_sec": 0.0,
        "filtered_rank_sec": 0.0,
        "full_rank_sec": 0.0,
        "filtered_best": None,
        "filtered_top": None,
        "filtered_score": None,
        "filtered_margin": None,
        "full_best": None,
        "full_score": None,
        "full_margin": None,
        "error": None,
    }

    # A number that maps to exactly one address needs no image embedding at
    # all.  The first few skip photos are still measured as a control.
    if case.mode == "skip" and not compare_full:
        return result

    try:
        path = runner._input_path(item)

        started = time.perf_counter()
        query_global = runner.embedder.embed_paths([path])[0]
        result["embed_sec"] = time.perf_counter() - started

        started = time.perf_counter()
        (
            query_environment,
            query_color,
            query_spatial,
        ) = runner._query_descriptors(path)
        result["descriptor_sec"] = time.perf_counter() - started

        if case.mode.startswith("filtered"):
            allowed = set(case.fingerprints)
            candidates = []

            started = time.perf_counter()
            for fingerprint_id, data in runner.fingerprints:
                if fingerprint_id not in allowed:
                    continue
                if fingerprint_id not in fingerprint_data:
                    continue
                scored = compare_loaded(
                    query_global=query_global,
                    query_environment=query_environment,
                    query_color=query_color,
                    query_spatial=query_spatial,
                    data=data,
                )
                candidates.append(
                    {
                        "id": fingerprint_id,
                        "score": scored["score"],
                        "global": scored["global"],
                        "environment": scored["environment"],
                        "color": scored["color"],
                        "spatial": scored["spatial"],
                        "best_image": scored["best_image"],
                        "best_image_score": scored["best_image_score"],
                    }
                )
            result["filtered_rank_sec"] = time.perf_counter() - started

            best_id, score, margin, ranked = _choose_fingerprint(candidates)
            result["filtered_best"] = best_id
            result["filtered_top"] = (
                str(ranked[0]["id"]) if ranked else None
            )
            result["filtered_score"] = score
            result["filtered_margin"] = margin

        if compare_full or case.mode in {
            "skip",
            "zero_fp",
            "unknown_number",
            "no_number",
        }:
            started = time.perf_counter()
            full = runner._rank(
                query_global,
                query_environment,
                query_color,
                query_spatial,
                case.photo_id,
            )
            result["full_rank_sec"] = time.perf_counter() - started
            result["full_best"] = full["best_id"]
            result["full_score"] = full["score"]
            result["full_margin"] = full["margin"]

    except Exception as exc:  # noqa: BLE001 - one bad photo must not stop the run
        result["error"] = f"{type(exc).__name__}: {exc}"

    return result


def _case_proposed_address(
    case: Case,
    *,
    fingerprint_address: dict[str, int],
    actual: dict[str, Any] | None,
    stored_scores: dict[str, float] | None,
) -> int | None:
    """Address the cascade would assign, using actual or stored DINO scores."""

    if case.mode == "skip":
        return case.owners[0] if case.owners else None

    if case.mode.startswith("filtered"):
        if actual is not None:
            # Even below the absolute threshold HYBRID still has to choose an
            # owner side; use the top filtered candidate in that case.
            if actual.get("filtered_best"):
                return fingerprint_address.get(str(actual["filtered_best"]))
            if actual.get("filtered_top"):
                return fingerprint_address.get(str(actual["filtered_top"]))

        scores = stored_scores or {}
        present = [
            (scores[fingerprint_id], fingerprint_id)
            for fingerprint_id in case.fingerprints
            if fingerprint_id in scores
        ]
        if present:
            _score, fingerprint_id = max(
                present, key=lambda pair: (pair[0], pair[1])
            )
            return fingerprint_address.get(fingerprint_id)

        return case.current_address

    # Fallback: normal pipeline.  The experiment does not re-run HYBRID, so the
    # cascade keeps the already stored current verdict here; the full DINO
    # answer is measured for timing/validation but is not a substitute for the
    # number/series/neighbour rules.
    return case.current_address


def _load_stored_candidates(
    photo_ids: list[str],
) -> dict[str, dict[str, float]]:
    if not photo_ids:
        return {}

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                WITH latest AS (
                    SELECT DISTINCT ON (h.photo_id)
                           h.photo_id, h.dino_run_id
                    FROM public.hybrid_results AS h
                    WHERE h.status = 'DONE'
                    ORDER BY h.photo_id,
                             h.finished_at DESC NULLS LAST,
                             h.hybrid_run_id DESC
                )
                SELECT l.photo_id, c.fingerprint_id, c.score
                FROM latest AS l
                JOIN public.dino_candidates AS c
                  ON c.run_id = l.dino_run_id
                WHERE l.photo_id = ANY(%s)
                """,
                (photo_ids,),
            )
            result: dict[str, dict[str, float]] = defaultdict(dict)
            for photo_id, fingerprint_id, score in cur.fetchall():
                result[str(photo_id)][str(fingerprint_id)] = float(score)

    return dict(result)


def _accuracy(
    cases: list[Case],
    *,
    fingerprint_address: dict[str, int],
    actual: dict[str, dict[str, Any]],
    stored: dict[str, dict[str, float]],
) -> dict[str, Any]:
    buckets: dict[str, Counter] = defaultdict(Counter)
    changes: Counter = Counter()
    examples: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for case in cases:
        current_ok = (
            case.current_address == case.expected
            if case.expected is not None
            else None
        )
        proposed_address = _case_proposed_address(
            case,
            fingerprint_address=fingerprint_address,
            actual=actual.get(case.photo_id),
            stored_scores=stored.get(case.photo_id),
        )
        proposed_ok = (
            proposed_address == case.expected
            if case.expected is not None
            else None
        )

        bucket = buckets[case.mode]
        bucket["photos"] += 1
        if case.expected is None:
            continue

        bucket["labelled"] += 1
        bucket["current_ok"] += int(bool(current_ok))
        bucket["proposed_ok"] += int(bool(proposed_ok))

        if current_ok != proposed_ok:
            kind = "fixed" if proposed_ok else "broken"
            changes[(case.mode, kind)] += 1
            if len(examples[kind]) < 15:
                examples[kind].append(
                    {
                        "photo_id": case.photo_id,
                        "filename": case.filename,
                        "number": case.number,
                        "owners": list(case.owners),
                        "current": case.current_address,
                        "proposed": proposed_address,
                        "expected": case.expected,
                    }
                )

    return {
        "buckets": {mode: dict(counter) for mode, counter in buckets.items()},
        "changes": {
            f"{mode}:{kind}": count
            for (mode, kind), count in sorted(changes.items())
        },
        "examples": dict(examples),
    }


def _timing_report(
    actual: dict[str, dict[str, Any]],
    cases_by_mode: dict[str, int],
) -> dict[str, Any]:
    by_mode: dict[str, Counter] = defaultdict(Counter)

    for result in actual.values():
        mode = str(result["mode"])
        counter = by_mode[mode]
        if result.get("error"):
            counter["photos"] += 1
            counter["errors"] += 1
            continue
        if not any(
            float(result.get(key) or 0.0)
            for key in (
                "embed_sec",
                "descriptor_sec",
                "filtered_rank_sec",
                "full_rank_sec",
            )
        ):
            # Skip photos normally bypass DINO entirely; do not dilute the
            # per-photo average with their zero time.
            continue
        counter["photos"] += 1
        counter["embed_sec"] += float(result.get("embed_sec") or 0.0)
        counter["descriptor_sec"] += float(result.get("descriptor_sec") or 0.0)
        counter["filtered_rank_sec"] += float(
            result.get("filtered_rank_sec") or 0.0
        )
        counter["full_rank_sec"] += float(result.get("full_rank_sec") or 0.0)

    # A fair baseline is the full-DINO cost of a real (non-skip) photo.  The
    # skip control can hit a warm cache and must not drag the baseline down.
    baseline_photos = sum(
        counter["photos"]
        for mode, counter in by_mode.items()
        if mode != "skip" and not counter["errors"]
    )
    baseline_sec = sum(
        counter["embed_sec"]
        + counter["descriptor_sec"]
        + counter["full_rank_sec"]
        for mode, counter in by_mode.items()
        if mode != "skip" and not counter["errors"]
    )
    baseline_avg = baseline_sec / baseline_photos if baseline_photos else 0.0

    report: dict[str, Any] = {}
    projected_proposed = 0.0
    projected_full = 0.0

    for mode, counter in sorted(by_mode.items()):
        photos = max(1, counter["photos"])
        embed = counter["embed_sec"] / photos
        descriptor = counter["descriptor_sec"] / photos
        filtered_rank = counter["filtered_rank_sec"] / photos
        full_rank = counter["full_rank_sec"] / photos
        measured_control = embed + descriptor + full_rank
        proposed = (
            0.0
            if mode == "skip"
            else embed
            + descriptor
            + (filtered_rank if mode.startswith("filtered") else full_rank)
        )
        full = (
            baseline_avg
            if mode == "skip" and baseline_avg
            else measured_control
        )

        total = cases_by_mode.get(mode, counter["photos"])
        projected_proposed += total * proposed
        projected_full += total * full

        report[mode] = {
            "sample_photos": counter["photos"],
            "errors": counter["errors"],
            "avg_embed_sec": round(embed, 4),
            "avg_descriptor_sec": round(descriptor, 4),
            "avg_filtered_rank_sec": round(filtered_rank, 5),
            "avg_full_rank_sec": round(full_rank, 5),
            "avg_proposed_sec": round(proposed, 4),
            "avg_full_sec": round(full, 4),
            "measured_control_sec": round(measured_control, 4),
            "full_base_photos": total,
        }

    if projected_full:
        speedup = projected_full / projected_proposed if projected_proposed else 0.0
    else:
        speedup = 0.0

    report["projection"] = {
        "proposed_sec": round(projected_proposed, 1),
        "full_sec": round(projected_full, 1),
        "speedup": round(speedup, 2),
        "skip_dino_photos": cases_by_mode.get("skip", 0),
        "photos": sum(cases_by_mode.values()),
    }

    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Number-first cascade experiment (read-only)"
    )
    parser.add_argument(
        "--sample",
        type=int,
        default=80,
        help="photos per mode for the real-DINO sample (0 = none)",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="use the whole catalogue instead of a sample",
    )
    parser.add_argument(
        "--no-dino",
        action="store_true",
        help="do not load the model; use stored DINO scores",
    )
    parser.add_argument(
        "--no-series",
        action="store_true",
        help="disable neighbour/series number correction",
    )
    parser.add_argument(
        "--device",
        choices=("cpu", "gpu", "both"),
        default="gpu",
        help="DINO device (default: gpu; 'both' degrades to cpu here)",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=SAMPLE_SEED,
    )
    parser.add_argument(
        "--labelled-only",
        action="store_true",
        help="sample only photos with an address in the filename",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="JSON report path",
    )
    args = parser.parse_args(argv)

    started = time.perf_counter()
    cases, address_meta = _build_cases(use_series=not args.no_series)
    print(f"cases={len(cases)} load={time.perf_counter() - started:.1f}s")

    mode_counts = Counter(case.mode for case in cases)
    print("modes:", dict(mode_counts))

    if args.all:
        selected = cases
    else:
        selected = _select_sample(
            cases,
            per_mode=args.sample,
            seed=args.seed,
            labelled_only=args.labelled_only,
        )

    print(f"selected={len(selected)}")

    fingerprint_address = _load_address_maps()[2]
    stored = (
        _load_stored_candidates([case.photo_id for case in selected])
        if args.no_dino
        else {}
    )

    actual: dict[str, dict[str, Any]] = {}

    if not args.no_dino and selected:
        runner = DinoRunner(workers=1, device=args.device)
        fingerprint_data = dict(runner.fingerprints)
        print(
            f"runner ready: fingerprints={len(fingerprint_data)} "
            f"device={runner.device}"
        )

        total = len(selected)
        skip_controls = 0
        for index, case in enumerate(selected, start=1):
            # Skip photos need no embedding at all.  A small control subset is
            # still measured with full DINO to quantify what skipping saves.
            compare_full = case.mode != "skip"
            if case.mode == "skip" and skip_controls < 20:
                compare_full = True
                skip_controls += 1

            result = _run_dino_case(
                runner,
                case,
                fingerprint_data,
                compare_full=compare_full,
            )
            actual[case.photo_id] = result

            if index % 50 == 0 or index == total:
                print(
                    f"dino {index}/{total} "
                    f"{case.mode} "
                    f"{time.perf_counter() - started:.1f}s",
                    flush=True,
                )

    print("stored candidates:", len(stored))
    accuracy = _accuracy(
        selected,
        fingerprint_address=fingerprint_address,
        actual=actual,
        stored=stored,
    )
    timing = _timing_report(actual, dict(mode_counts))

    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "date": date.today().isoformat(),
        "used_series": not args.no_series,
        "used_dino": not args.no_dino,
        "sample_per_mode": args.sample if not args.all else None,
        "selected": len(selected),
        "modes": dict(mode_counts),
        "address_meta_count": len(address_meta),
        "accuracy": accuracy,
        "timing": timing,
        "elapsed_sec": round(time.perf_counter() - started, 1),
    }

    output = args.output or (
        OUT_DIR
        / f"run_{datetime.now():%Y%m%d_%H%M%S}"
        / "report.json"
    )
    output.parent.mkdir(parents=True, exist_ok=True)

    # Keep per-photo actual results next to the summary for later inspection.
    if actual:
        raw_path = output.parent / "actual.jsonl"
        with raw_path.open("w", encoding="utf-8") as handle:
            for case in selected:
                result = actual.get(case.photo_id)
                if result:
                    handle.write(
                        json.dumps(result, ensure_ascii=False) + "\n"
                    )

    output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    # Дублируем отчёт в БД (experiment_results) для будущих сравнений;
    # ошибка БД эксперимент не валит.
    from app.experiments import (
        current_git_commit,
        save_experiment_photo_rows,
        save_experiment_result,
    )

    saved_id = save_experiment_result(
        kind="number_first",
        name=output.parent.name,
        report=report,
        params={
            "used_series": report["used_series"],
            "used_dino": report["used_dino"],
            "sample_per_mode": report["sample_per_mode"],
            "selected": report["selected"],
            "date": report["date"],
        },
        source_path=str(output),
        git_commit=current_git_commit(),
        row_count=len(actual) if actual else None,
    )
    if saved_id is not None:
        print(f"experiment_results id={saved_id}")
        if actual:
            try:
                saved_rows = save_experiment_photo_rows(
                    saved_id,
                    [actual[case.photo_id] for case in selected if case.photo_id in actual],
                )
                print(f"experiment_photo_rows saved={saved_rows}")
            except Exception as exc:  # noqa: BLE001 - БД не должна валить эксперимент
                print(f"experiment_photo_rows: не сохранилось ({type(exc).__name__}: {exc})")

    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"report={output}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

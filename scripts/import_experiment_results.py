"""Импорт существующих отчётов экспериментов в experiment_results.

Сканирует data/experiments/number_first/*/report.json (и actual.jsonl рядом
для row_count) и сохраняет каждый отчёт в БД. Идемпотентно по
(kind, source_path): повторный запуск заменяет строку.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.experiments import save_experiment_photo_rows, save_experiment_result  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "data" / "experiments" / "number_first"


def _kind_for(name: str) -> str:
    if name == "arbitration_dry_run":
        return "arbitration_dry_run"
    if name.startswith("pilot"):
        return "pipeline_pilot"
    return "number_first"


def main() -> int:
    if not BASE.exists():
        print(f"нет папки {BASE}")
        return 1

    saved = 0
    for report_path in sorted(BASE.glob("*/report.json")):
        name = report_path.parent.name
        report = json.loads(report_path.read_text(encoding="utf-8"))
        if not isinstance(report, dict):
            report = {"value": report}

        raw_path = report_path.parent / "actual.jsonl"
        photo_rows: list[dict] = []
        if raw_path.exists():
            with raw_path.open(encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if line:
                        photo_rows.append(json.loads(line))
        row_count = len(photo_rows) or None

        params = {
            key: report[key]
            for key in ("used_series", "used_dino", "sample_per_mode",
                        "selected", "date", "dry_run", "runs", "run_id")
            if key in report
        }

        row_id = save_experiment_result(
            kind=_kind_for(name),
            name=name,
            report=report,
            params=params,
            source_path=str(report_path.relative_to(ROOT)),
            row_count=row_count,
            replace=True,
        )
        saved_photos = 0
        if row_id is not None and photo_rows:
            saved_photos = save_experiment_photo_rows(row_id, photo_rows)
        print(f"{name}: id={row_id} rows={row_count} photos_saved={saved_photos}")
        saved += int(row_id is not None)

    print(f"saved {saved} experiment results")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

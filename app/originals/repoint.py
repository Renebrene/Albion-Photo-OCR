from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any, Callable


def _script_module():
    script = Path(__file__).resolve().parents[2] / "scripts" / "repair_missing_originals.py"
    spec = importlib.util.spec_from_file_location("repair_missing_originals", script)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def run(
    *,
    from_folder: str,
    scope: str | None = None,
    apply: bool = False,
    control: Callable[[str, dict[str, Any] | None], None] | None = None,
) -> dict[str, Any]:
    def report(stage: str, progress: dict[str, Any] | None = None) -> None:
        if control is not None:
            control(stage, progress)

    folder = Path(from_folder).expanduser()
    if not folder.is_dir():
        raise ValueError(f"folder not found: {folder}")

    mod = _script_module()
    report("scan_db", {"folder": str(folder), "apply": apply})
    rows = mod._rows(scope)
    broken_rows = [row for row in rows if not mod._row_present(row)]
    report(
        "scan_folder",
        {"checked": len(rows), "broken": len(broken_rows), "folder": str(folder)},
    )
    # Метаданные читаются только для кандидатов сломанных записей (и только
    # с совпадающим размером) — в штатном случае проверка не открывает ни
    # одного файла. Потоки — внутри _candidates_for_broken.
    candidates = mod._candidates_for_broken(str(folder), broken_rows)
    report("plan", {"checked": len(rows), "candidates": len(candidates)})
    result = mod.plan(rows, candidates)

    repairable = result.get("repairable") or []
    ambiguous = result.get("ambiguous") or []
    outside_roots = result.get("outside_roots") or []
    broken = result.get("broken")
    broken_count = len(broken) if isinstance(broken, list) else int(broken or 0)

    updated = 0
    report_path = None
    if apply and repairable:
        report("apply", {"repairable": len(repairable)})
        updated, rp = mod.apply(repairable)
        report_path = str(rp) if rp else None

    return {
        "checked": result.get("checked", 0),
        "already_ok": result.get("already_ok", 0),
        "broken": broken_count,
        "repairable_count": len(repairable),
        "ambiguous_count": len(ambiguous) if isinstance(ambiguous, list) else int(ambiguous or 0),
        "outside_roots_count": len(outside_roots) if isinstance(outside_roots, list) else int(outside_roots or 0),
        "applied": bool(apply),
        "updated": updated,
        "report_path": report_path,
        "from_folder": str(folder),
    }

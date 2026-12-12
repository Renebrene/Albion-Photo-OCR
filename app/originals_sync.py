"""Synchronize registered photos with originals before a full recalculation."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

from app.ingest.database import get_connection
from app.ingest.metadata_pipeline import process_file_metadata

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}


class CandidateMap(dict[str, list[str]]):
    """photo_id -> paths, plus files which could not be inspected safely."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.scan_failures: list[dict] = []


def _inside(path: str, root: str) -> bool:
    try:
        abs_path = os.path.realpath(os.path.abspath(str(path)))
        abs_root = os.path.realpath(os.path.abspath(str(root)))
        return os.path.commonpath([abs_path, abs_root]) == abs_root
    except (OSError, RuntimeError, ValueError):
        return False


def _inside_allowed_roots(path: str) -> bool:
    """Optional ORIGINALS_ROOTS check; source scanning itself stays explicit."""

    try:
        from app.api.config import ORIGINALS_ROOTS
    except Exception:  # noqa: BLE001 - containment checks above still apply
        return True

    if not ORIGINALS_ROOTS:
        return True

    return any(_inside(path, str(root)) for root in ORIGINALS_ROOTS)


def _candidates(folder: str) -> dict[str, list[str]]:
    """Registered photo_id -> existing originals under `folder`."""

    found = CandidateMap()

    if not os.path.isdir(folder):
        return found

    for base, dirs, files in os.walk(folder):
        # Trash/caches contain copies which must not resurrect or rename photos.
        dirs[:] = [
            name
            for name in dirs
            if name not in {".trash", ".debris", "__pycache__", ".git"}
        ]

        for name in sorted(files):
            if Path(name).suffix.lower() not in IMAGE_SUFFIXES:
                continue

            path = os.path.abspath(os.path.join(base, name))

            try:
                record = process_file_metadata(path)
            except Exception as exc:  # noqa: BLE001 - report, don't assume absence
                # Broken/unreadable originals are left for PREVIEW to report;
                # they must not hide a readable renamed copy with the same id.
                found.scan_failures.append(
                    {"path": path, "error": f"{type(exc).__name__}: {exc}"}
                )
                continue

            found.setdefault(str(record.photo_id), []).append(path)

    return found


def _write_source_change_backup(
    root: str,
    renamed: list[dict],
    removed: list[dict],
) -> str | None:
    """Save old/new source-path recovery trace for renames/removals.

    This is a recovery trace, not a replacement for a full database backup.
    """

    if not renamed and not removed:
        return None

    report_dir = Path(os.getenv("SCENE_DATA", "data")) / "reports"
    report_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    path = report_dir / f"originals_sync_{stamp}.json"

    with path.open("w", encoding="utf-8") as stream:
        json.dump(
            {
                "checked_at": datetime.now(timezone.utc).isoformat(),
                "root": root,
                "renamed": renamed,
                "removed": removed,
                "note": "Source-path recovery trace; take a full DB backup for complete rollback.",
            },
            stream,
            ensure_ascii=False,
            indent=2,
        )

    return str(path)


def _remove_preview_files(photo_ids: list[str]) -> int:
    """Remove generated previews only for photo records confirmed removed."""

    if not photo_ids:
        return 0

    try:
        from app.api.config import PREVIEW_ROOT
        from app.preview.inventory import _inside_preview_root
    except Exception:  # noqa: BLE001 - database cleanup remains valid
        return 0

    removed_files = 0
    wanted = set(photo_ids)

    for size in ("small", "middle"):
        directory = Path(PREVIEW_ROOT) / size

        try:
            entries = list(directory.iterdir())
        except OSError:
            continue

        for path in entries:
            name = path.name
            if not any(name == pid or name.startswith(pid + ".") for pid in wanted):
                continue
            if not path.is_file() or not _inside_preview_root(path):
                continue

            try:
                path.unlink()
                removed_files += 1
            except OSError:
                continue

    return removed_files


def sync_folder_originals(folder: str) -> dict:
    """
    Re-point renamed originals and remove records whose originals were deleted.

    Only photos whose registered `source_path` lies inside `folder` are touched.
    Nothing is purged when `folder` itself is unavailable. Existing duplicates
    and ambiguous renames are not guessed. Recognition derivatives need no
    rebuild by hand here; FULL_RECHECK rebuilds them after INGEST.
    """

    root = os.path.abspath(folder)
    root_available = os.path.isdir(root)

    if not root_available:
        return {
            "checked": 0,
            "renamed": 0,
            "removed": 0,
            "root_unavailable": root,
            "scan_failures": [],
            "scan_complete": False,
            "removals_blocked_by_scan_errors": True,
            "directory_missing": root,
            "outside_roots": [],
            "ambiguous": [],
            "ambiguous_renames": [],
        }

    candidates = _candidates(root)
    scan_failures = list(getattr(candidates, "scan_failures", []) or [])

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT photo_id, source_path, filename FROM public.photos ORDER BY photo_id"
            )
            rows = [
                {"photo_id": str(pid), "source_path": str(path or ""), "filename": name}
                for pid, path, name in cur.fetchall()
            ]

    registered_paths = {row["source_path"] for row in rows if row["source_path"]}
    renamed: list[dict] = []
    renamed_ids: set[str] = set()
    blocked_removal_ids: set[str] = set()
    ambiguous: list[dict] = []
    outside_roots: list[dict] = []
    directory_missing: list[str] = []

    for row in rows:
        source_path = row["source_path"]
        if not source_path or os.path.isfile(source_path):
            continue
        if not _inside(source_path, root):
            outside_roots.append(
                {"photo_id": row["photo_id"], "source_path": source_path}
            )
            continue

        if not os.path.isdir(os.path.dirname(source_path)):
            directory_missing.append(source_path)

        photo_id = row["photo_id"]
        matches = sorted(set(candidates.get(photo_id, [])))

        if len(matches) > 1:
            # Не выбираем копию наугад и не удаляем строку как «пропавшую».
            ambiguous.append(
                {
                    "photo_id": photo_id,
                    "old_path": source_path,
                    "matches": matches,
                }
            )
            blocked_removal_ids.add(photo_id)
            continue

        if len(matches) == 1:
            new_path = matches[0]

            if new_path in registered_paths or new_path == source_path:
                blocked_removal_ids.add(photo_id)
                ambiguous.append(
                    {
                        "photo_id": photo_id,
                        "old_path": source_path,
                        "matches": matches,
                        "reason": "target_already_registered",
                    }
                )
                continue

            if not _inside(new_path, root) or not _inside_allowed_roots(new_path):
                blocked_removal_ids.add(photo_id)
                outside_roots.append(
                    {"photo_id": photo_id, "new_path": new_path}
                )
                continue

            renamed.append(
                {
                    "photo_id": photo_id,
                    "old_path": source_path,
                    "old_filename": row["filename"],
                    "new_path": new_path,
                    "new_filename": os.path.basename(new_path),
                }
            )
            renamed_ids.add(photo_id)
            registered_paths.add(new_path)

    if renamed:
        with get_connection() as conn:
            with conn.cursor() as cur:
                for item in renamed:
                    cur.execute(
                        """
                        UPDATE public.photos
                        SET source_path = %s, filename = %s
                        WHERE photo_id = %s
                        """,
                        (item["new_path"], item["new_filename"], item["photo_id"]),
                    )

    # Re-read registered paths and remove only confirmed missing originals in
    # this folder. Renamed rows have already been repaired above.
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT photo_id, source_path FROM public.photos")
            current_rows = [(str(pid), str(path or "")) for pid, path in cur.fetchall()]

    missing_ids = [
        photo_id
        for photo_id, source_path in current_rows
        if photo_id not in blocked_removal_ids
        and photo_id not in renamed_ids
        and source_path
        and _inside(source_path, root)
        and not os.path.isfile(source_path)
        and not scan_failures
    ]

    removed = 0
    preview_files_removed = 0
    backup_path = None
    backup_error = None

    if renamed or missing_ids:
        removed_source_rows = [
            {"photo_id": photo_id, "source_path": source_path}
            for photo_id, source_path in current_rows
            if photo_id in set(missing_ids)
        ]
        try:
            backup_path = _write_source_change_backup(
                root,
                renamed,
                removed_source_rows,
            )
        except OSError as exc:
            backup_error = str(exc)
            if missing_ids:
                # Confirmed deletion needs a recovery trace; renames already
                # repointed are safe and can be undone from this process only
                # if a later full backup exists.
                missing_ids = []

    if missing_ids:
        with get_connection() as conn:
            with conn.cursor() as cur:
                for start in range(0, len(missing_ids), 500):
                    chunk = missing_ids[start : start + 500]
                    cur.execute(
                        "DELETE FROM public.photos WHERE photo_id = ANY(%s)",
                        (chunk,),
                    )
                    removed += cur.rowcount

        preview_files_removed = _remove_preview_files(missing_ids)

    return {
        "checked": len(rows),
        "scan_failures": scan_failures,
        "scan_complete": not scan_failures,
        "removals_blocked_by_scan_errors": bool(scan_failures),
        "backup": backup_path,
        **({"backup_error": backup_error} if backup_error else {}),
        "renamed": len(renamed),
        "renamed_items": renamed[:50],
        "removed": removed,
        "preview_files_removed": preview_files_removed,
        "renamed_ids": sorted(renamed_ids),
        "ambiguous": ambiguous,
        "ambiguous_renames": ambiguous,
        "outside_roots": outside_roots,
        "directory_missing": directory_missing,
    }


def resync_originals(folder: str) -> dict:
    """Public name for the safe originals synchronization used by FULL_RECHECK."""

    return sync_folder_originals(folder)

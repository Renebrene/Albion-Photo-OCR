from __future__ import annotations

import os
from pathlib import Path

import pytest

from app.originals_sync import resync_originals, sync_folder_originals


class Cursor:
    def __init__(self, db):
        self.db = db
        self.mode = ""
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def execute(self, sql, params=None):
        self.db.executed.append((sql, params))
        self.rowcount = 0
        params = params or ()

        if sql.lstrip().startswith("SELECT photo_id, source_path, filename"):
            self.mode = "rows"
        elif sql.lstrip().startswith("SELECT photo_id, source_path FROM"):
            self.mode = "current"
        elif sql.lstrip().startswith("UPDATE public.photos"):
            new_path, new_filename, photo_id = params
            for row in self.db.rows:
                if row[0] == photo_id:
                    self.db.current[photo_id] = new_path
            self.db.updated.append(params)
            self.rowcount = 1
        elif sql.lstrip().startswith("DELETE FROM public.photos"):
            ids = params[0]
            for photo_id in ids:
                self.db.deleted.extend(ids)
                self.rowcount += 1
            for photo_id in ids:
                self.db.current.pop(photo_id, None)
        else:
            raise AssertionError(f"unexpected SQL: {sql}")

    def fetchall(self):
        if self.mode == "rows":
            return list(self.db.rows)
        if self.mode == "current":
            return [(photo_id, source_path) for photo_id, source_path in self.db.current.items()]
        return []


class Connection:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def cursor(self):
        return Cursor(self.db)


class DB:
    def __init__(self, rows, current=None):
        self.rows = rows
        self.current = current or {row[0]: row[1] for row in rows}
        self.executed = []
        self.updated = []
        self.deleted = []

    def connect(self):
        return Connection(self)


def _db(monkeypatch, rows):
    db = DB(rows)
    monkeypatch.setattr("app.originals_sync.get_connection", db.connect)
    return db


def test_root_unavailable_never_queries_or_deletes(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "app.originals_sync.get_connection",
        lambda: pytest.fail("root unavailable must not touch the database"),
    )

    result = sync_folder_originals(str(tmp_path / "not-mounted"))

    assert result["root_unavailable"]
    assert result["directory_missing"]
    assert result["renamed"] == 0
    assert result["removed"] == 0


def test_unique_rename_repoints_without_deleting(monkeypatch, tmp_path):
    root = tmp_path
    old_path = root / "old.jpg"
    new_path = root / "new.jpg"
    photo_id = "PH_1"
    db = _db(monkeypatch, [(photo_id, str(old_path), "old.jpg")])
    monkeypatch.setattr("app.originals_sync._candidates", lambda _folder: {photo_id: [str(new_path)]})
    monkeypatch.setattr("app.api.config.ORIGINALS_ROOTS", [root])

    monkeypatch.setenv("SCENE_DATA", str(tmp_path / "scene-data"))

    result = resync_originals(str(root))

    assert result["renamed"] == 1
    assert result["removed"] == 0
    assert db.updated == [(str(new_path), "new.jpg", photo_id)]
    assert db.deleted == []
    assert result["renamed_items"][0]["old_path"] == str(old_path)
    assert result["renamed_items"][0]["new_path"] == str(new_path)


def test_ambiguous_rename_is_reported_and_does_not_delete(monkeypatch, tmp_path):
    root = tmp_path
    old_path = root / "old.jpg"
    photo_id = "PH_1"
    db = _db(monkeypatch, [(photo_id, str(old_path), "old.jpg")])
    monkeypatch.setattr(
        "app.originals_sync._candidates",
        lambda _folder: {photo_id: [str(root / "a.jpg"), str(root / "b.jpg")]},
    )

    result = sync_folder_originals(str(root))

    assert result["renamed"] == 0
    assert result["removed"] == 0
    assert len(result["ambiguous"]) == 1
    assert result["ambiguous"][0]["matches"] == sorted([str(root / "a.jpg"), str(root / "b.jpg")])
    assert db.deleted == []


def test_rename_target_conflict_is_reported_and_does_not_delete(monkeypatch, tmp_path):
    root = tmp_path
    photo_id = "PH_1"
    old_path = root / "old.jpg"
    target = root / "new.jpg"
    db = _db(
        monkeypatch,
        [
            (photo_id, str(old_path), "old.jpg"),
            ("PH_2", str(target), "new.jpg"),
        ],
    )
    target.write_bytes(b"occupied")
    monkeypatch.setattr("app.originals_sync._candidates", lambda _folder: {photo_id: [str(target)]})

    result = sync_folder_originals(str(root))

    assert result["renamed"] == 0
    assert result["removed"] == 0
    assert result["ambiguous"][0]["reason"] == "target_already_registered"
    assert photo_id not in db.deleted


def test_confirmed_missing_original_inside_root_is_removed(monkeypatch, tmp_path):
    root = tmp_path
    photo_id = "PH_1"
    source_path = root / "gone.jpg"
    db = _db(monkeypatch, [(photo_id, str(source_path), "gone.jpg")])
    monkeypatch.setattr("app.originals_sync._candidates", lambda _folder: {})
    monkeypatch.setenv("SCENE_DATA", str(tmp_path / "scene-data"))

    result = sync_folder_originals(str(root))

    assert result["renamed"] == 0
    assert result["removed"] == 1
    assert db.deleted == [photo_id]


def test_missing_original_outside_root_is_not_removed(monkeypatch, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    photo_id = "PH_1"
    source_path = tmp_path / "elsewhere" / "gone.jpg"
    db = _db(monkeypatch, [(photo_id, str(source_path), "gone.jpg")])
    monkeypatch.setattr("app.originals_sync._candidates", lambda _folder: {})

    result = sync_folder_originals(str(root))

    assert result["removed"] == 0
    assert result["outside_roots"]
    assert db.deleted == []


def test_existing_original_is_not_removed_or_renamed(monkeypatch, tmp_path):
    root = tmp_path
    photo_id = "PH_1"
    source_path = root / "keep.jpg"
    source_path.write_bytes(b"not really an image; sync only checks presence")
    db = _db(monkeypatch, [(photo_id, str(source_path), "keep.jpg")])
    monkeypatch.setattr("app.originals_sync._candidates", lambda _folder: {})

    result = sync_folder_originals(str(root))

    assert result["renamed"] == 0
    assert result["removed"] == 0
    assert db.deleted == []


def test_candidates_discovery_and_rename_scan_are_available():
    from app.originals_sync import _candidates

    assert callable(_candidates)


def test_candidates_discovers_readable_new_originals(tmp_path):
    from PIL import Image

    from app.originals_sync import _candidates

    image = tmp_path / "new_photo.jpg"
    Image.new("RGB", (8, 8), (1, 2, 3)).save(image, format="JPEG")

    found = _candidates(str(tmp_path))

    assert len(found) == 1
    matches = next(iter(found.values()))
    assert matches == [str(image.absolute())]


def test_remove_preview_files_only_removes_removed_photo_id(monkeypatch, tmp_path):
    from app.originals_sync import _remove_preview_files
    import app.api.config as api_config
    import app.preview.inventory as preview_inventory

    preview_root = tmp_path / "preview"
    (preview_root / "small").mkdir(parents=True)
    (preview_root / "middle").mkdir(parents=True)
    (preview_root / "small" / "PH_1.webp").write_bytes(b"x")
    (preview_root / "middle" / "PH_1.webp").write_bytes(b"x")
    (preview_root / "small" / "PH_10.webp").write_bytes(b"x")
    (preview_root / "small" / "PH_2.webp").write_bytes(b"x")

    monkeypatch.setattr(api_config, "PREVIEW_ROOT", preview_root)
    monkeypatch.setattr(preview_inventory, "PREVIEW_ROOT", preview_root)

    assert _remove_preview_files(["PH_1"]) == 2
    assert not (preview_root / "small" / "PH_1.webp").exists()
    assert not (preview_root / "middle" / "PH_1.webp").exists()
    assert (preview_root / "small" / "PH_10.webp").exists()
    assert (preview_root / "small" / "PH_2.webp").exists()


def test_unreadable_original_blocks_confirmed_missing_cleanup(monkeypatch, tmp_path):
    root = tmp_path
    (root / "broken.jpg").write_bytes(b"this is not a readable image")
    photo_id = "PH_1"
    source_path = root / "gone.jpg"
    db = _db(monkeypatch, [(photo_id, str(source_path), "gone.jpg")])
    monkeypatch.setenv("SCENE_DATA", str(tmp_path / "scene-data"))

    result = sync_folder_originals(str(root))

    assert result["scan_failures"]
    assert result["scan_complete"] is False
    assert result["removals_blocked_by_scan_errors"] is True
    assert result["removed"] == 0
    assert db.deleted == []

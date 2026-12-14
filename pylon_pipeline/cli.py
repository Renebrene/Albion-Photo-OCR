"""CLI отдельного алгоритма пилонов.

Пример (из корня репозитория, со средой из ~/.config/scene-fingerprint.env):
    PYTHONPATH=. .venv/bin/python -m pylon_pipeline.cli all \
        --src "/home/alexice/Desktop/07,12" --workdir pylon-work

Фазы: detect (YOLO + кропы/полосы) -> ocr (Qwen по полосе) ->
embed (DINO кропов постера и полных кадров) -> eval (LOO по папкам).
Продакшн-БД не пишется; своя база — SQLite в workdir.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from dataclasses import replace
from pathlib import Path

import numpy as np
from PIL import Image

from pylon_pipeline.algorithm import (
    band_box,
    bottom_band_luminance,
    classify_family,
    extract_number,
    extract_suffix,
    fingerprint_id,  # noqa: F401 - re-export удобства для интеграторов
    majority_number,
)


def _init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS photos(
            photo_id TEXT PRIMARY KEY, folder TEXT, name TEXT, path TEXT,
            width INT, height INT
        );
        CREATE TABLE IF NOT EXISTS detections(
            photo_id TEXT PRIMARY KEY, folder TEXT, found INT, label TEXT,
            score REAL, bbox_x INT, bbox_y INT, bbox_w INT, bbox_h INT,
            aspect REAL, family TEXT, bottom_lum REAL, rescued INT
        );
        CREATE TABLE IF NOT EXISTS ocr_reads(
            photo_id TEXT, variant TEXT, number TEXT, suffix TEXT, text TEXT,
            PRIMARY KEY(photo_id, variant)
        );
        CREATE TABLE IF NOT EXISTS embeddings(
            photo_id TEXT, kind TEXT, vec BLOB,
            PRIMARY KEY(photo_id, kind)
        );
        """
    )
    conn.commit()


def _inventory(conn: sqlite3.Connection, src: Path) -> None:
    rows = []
    for folder_dir in sorted(p for p in src.iterdir() if p.is_dir()):
        for path in sorted(folder_dir.glob("*.JPG")):
            rows.append((f"{folder_dir.name}/{path.name}", folder_dir.name, path.name, str(path)))
    with conn:
        conn.executemany(
            "INSERT OR IGNORE INTO photos(photo_id,folder,name,path,width,height)"
            " VALUES (?,?,?, ?,0,0)".replace("?", "?"),
            rows,
        )


def phase_detect(conn: sqlite3.Connection, workdir: Path) -> None:
    from app.billboard.config import resolve_settings
    from app.billboard.detector import detect_billboards

    cfg = resolve_settings()
    rescue_cfg = {
        **cfg,
        "model": str(cfg.get("rescue_model") or "data/models/yolov8m-worldv2.pt"),
        "score": float(cfg.get("rescue_score") or 0.1),
    }
    crops = workdir / "crops"
    crops.mkdir(parents=True, exist_ok=True)

    photos = conn.execute("SELECT photo_id,folder,path FROM photos ORDER BY photo_id").fetchall()
    done = {r[0] for r in conn.execute("SELECT photo_id FROM detections")}
    for idx, (photo_id, folder, path) in enumerate(photos, 1):
        if photo_id in done:
            continue
        rescued = 0
        try:
            regs = detect_billboards(path, config=cfg)
            if not regs:
                regs = detect_billboards(path, config=rescue_cfg)
                rescued = 1 if regs else 0
        except Exception as exc:  # noqa: BLE001 - одна битая картинка не валит прогон
            print(f"detect ERR {photo_id}: {type(exc).__name__} {exc}", flush=True)
            regs = []

        with Image.open(path) as im:
            width, height = im.size
            conn.execute(
                "UPDATE photos SET width=?,height=? WHERE photo_id=?",
                (width, height, photo_id),
            )
            if regs:
                r = max(regs, key=lambda item: float(item.get("score") or 0))
                bbox = (int(r["bbox_x"]), int(r["bbox_y"]), int(r["bbox_w"]), int(r["bbox_h"]))
                bx, by, bw, bh = bbox
                safe = photo_id.replace("/", "_")
                poster = im.crop((bx, by, bx + bw, by + bh))
                poster.save(crops / f"{safe}.jpg", quality=90)
                im.crop(band_box(width, height, bbox)).save(
                    crops / f"{safe}.band.jpg", quality=92
                )
                conn.execute(
                    "INSERT OR REPLACE INTO detections VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        photo_id, folder, 1,
                        str(r.get("label") or r.get("class") or ""),
                        float(r.get("score") or 0), bx, by, bw, bh,
                        bh / max(1, bw), classify_family(bw, bh),
                        bottom_band_luminance(poster), rescued,
                    ),
                )
            else:
                conn.execute(
                    "INSERT OR REPLACE INTO detections VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (photo_id, folder, 0, "", 0, 0, 0, 0, 0, 0, "none", -1, rescued),
                )
        conn.commit()
        if idx % 10 == 0 or idx == len(photos):
            print(f"detect {idx}/{len(photos)}", flush=True)


def phase_ocr(conn: sqlite3.Connection, workdir: Path) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from scripts.ocr_number_probe import QwenBackend

    from app.billboard import ocr_config

    backend = QwenBackend(
        ocr_config.resolve_ocr_model(),
        os.getenv("OLLAMA_URL", "http://127.0.0.1:11434"),
        timeout=120.0,
    )
    crops = workdir / "crops"
    ids = [
        r[0]
        for r in conn.execute(
            "SELECT photo_id FROM detections WHERE found=1 ORDER BY photo_id"
        )
    ]
    have = {
        (r[0], r[1])
        for r in conn.execute("SELECT photo_id, variant FROM ocr_reads")
    }
    for idx, photo_id in enumerate(ids, 1):
        band_path = crops / f"{photo_id.replace('/', '_')}.band.jpg"
        if not band_path.exists():
            continue
        for variant in ("band", "band_left"):
            if (photo_id, variant) in have:
                continue
            if variant == "band_left":
                prev = conn.execute(
                    "SELECT number FROM ocr_reads WHERE photo_id=? AND variant='band'",
                    (photo_id,),
                ).fetchone()
                if prev and extract_number(prev[0], ""):
                    break
            with Image.open(band_path) as im:
                img = im.copy()
            if variant == "band_left":
                left = img.crop((0, 0, int(img.width * 0.58), img.height))
                img.close()
                img = left
            try:
                results = backend.read(img)
            except Exception as exc:  # noqa: BLE001
                results = [{"text": f"ERROR {exc}", "number": None, "suffix": None}]
            finally:
                img.close()
            res = results[0] if results else {}
            conn.execute(
                "INSERT OR REPLACE INTO ocr_reads VALUES (?,?,?,?,?)",
                (
                    photo_id,
                    variant,
                    extract_number(res.get("number"), res.get("text")),
                    extract_suffix(res.get("number"), res.get("text")),
                    str(res.get("text") or "")[:200],
                ),
            )
            conn.commit()
        if idx % 10 == 0 or idx == len(ids):
            print(f"ocr {idx}/{len(ids)}", flush=True)


def phase_embed(conn: sqlite3.Connection, workdir: Path) -> None:
    import torch

    from app.core.config import settings as core_settings
    from app.core.embedder import SceneEmbedder

    device = "cuda" if torch.cuda.is_available() else "cpu"
    embedder = SceneEmbedder(replace(core_settings, device=device))
    crops = workdir / "crops"
    photos = conn.execute("SELECT photo_id,path FROM photos ORDER BY photo_id").fetchall()

    for kind in ("poster", "full"):
        ids, images = [], []
        for photo_id, path in photos:
            if conn.execute(
                "SELECT 1 FROM embeddings WHERE photo_id=? AND kind=?", (photo_id, kind)
            ).fetchone():
                continue
            crop = crops / f"{photo_id.replace('/', '_')}.jpg"
            if kind == "poster" and not crop.exists():
                continue
            with Image.open(crop if kind == "poster" else path) as im:
                images.append(im.convert("RGB").copy())
            ids.append(photo_id)
        if not images:
            continue
        vectors = np.asarray(embedder.embed_images(images, batch_size=16), dtype=np.float32)
        with conn:
            conn.executemany(
                "INSERT OR REPLACE INTO embeddings VALUES (?,?,?)",
                [(pid, kind, vec.astype(np.float16).tobytes()) for pid, vec in zip(ids, vectors)],
            )
        print(f"embed {kind}: {len(ids)}", flush=True)


def evaluate(conn: sqlite3.Connection, workdir: Path) -> dict:
    folder_of = dict(conn.execute("SELECT photo_id, folder FROM photos").fetchall())
    dets = {
        r[0]: r[1:]
        for r in conn.execute(
            "SELECT photo_id,found,aspect,family FROM detections"
        )
    }
    reads: dict[str, list[str]] = defaultdict(list)
    for pid, number in conn.execute(
        "SELECT photo_id, number FROM ocr_reads WHERE number != ''"
    ):
        reads[pid].append(number)

    emb: dict[str, dict[str, np.ndarray]] = defaultdict(dict)
    for pid, kind, blob in conn.execute("SELECT photo_id,kind,vec FROM embeddings"):
        emb[pid][kind] = np.frombuffer(blob, dtype=np.float16).astype(np.float32)

    def norm(v):
        n = float(np.linalg.norm(v))
        return v / n if n else v

    def loo(kind: str) -> dict:
        total = correct = nn_correct = 0
        margins: list[float] = []
        confusions: Counter = Counter()
        folders = sorted({folder_of[p] for p in emb if kind in emb[p]})
        for pid in sorted(p for p in emb if kind in emb[p]):
            folder = folder_of[pid]
            if not any(p != pid and kind in emb[p] and folder_of[p] == folder for p in emb):
                continue
            query = norm(emb[pid][kind])
            scores = {}
            for other in folders:
                members = [
                    norm(emb[p][kind])
                    for p in emb
                    if p != pid and kind in emb[p] and folder_of[p] == other
                ]
                if members:
                    scores[other] = float(np.mean(members, axis=0) @ query)
            ranked = sorted(scores.items(), key=lambda kv: -kv[1])
            total += 1
            if ranked[0][0] == folder:
                correct += 1
            else:
                confusions[(folder, ranked[0][0])] += 1
            if len(ranked) > 1:
                margins.append(ranked[0][1] - ranked[1][1])
            best = max(
                (p for p in emb if p != pid and kind in emb[p]),
                key=lambda p: float(norm(emb[p][kind]) @ query),
                default=None,
            )
            if best and folder_of[best] == folder:
                nn_correct += 1
        return {
            "n": total,
            "prototype_correct": correct,
            "nn_correct": nn_correct,
            "margin_median": float(np.median(margins)) if margins else None,
            "confusions": {f"{a}->{b}": n for (a, b), n in confusions.most_common(15)},
        }

    folder_numbers = {}
    for folder in sorted(set(folder_of.values())):
        votes = [n for pid, ns in reads.items() if folder_of.get(pid) == folder for n in ns]
        if votes:
            folder_numbers[folder] = majority_number(votes)

    found = [p for p, d in dets.items() if d[0] == 1]
    summary = {
        "photos": len(folder_of),
        "detected": len(found),
        "pylon_family": sum(1 for p in found if dets[p][2] == "pylon"),
        "ocr_read_photos": len(reads),
        "folder_majority_number": folder_numbers,
        "dino_loo": {kind: loo(kind) for kind in ("poster", "full") if any(kind in emb[p] for p in emb)},
    }
    (workdir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=1), flush=True)
    return summary


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Пилоны: отдельный алгоритм (не основной пайплайн)")
    parser.add_argument(
        "phase", choices=("detect", "ocr", "embed", "eval", "all"), nargs="?", default="all"
    )
    parser.add_argument("--src", default="/home/alexice/Desktop/07,12")
    parser.add_argument("--workdir", default="pylon-work")
    args = parser.parse_args(argv)

    workdir = Path(args.workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    started = time.time()
    conn = sqlite3.connect(workdir / "pylons.sqlite")
    try:
        _init_db(conn)
        _inventory(conn, Path(args.src))
        if args.phase in ("detect", "all"):
            phase_detect(conn, workdir)
        if args.phase in ("ocr", "all"):
            phase_ocr(conn, workdir)
        if args.phase in ("embed", "all"):
            phase_embed(conn, workdir)
        if args.phase in ("eval", "all"):
            evaluate(conn, workdir)
    finally:
        conn.close()
    print(f"done in {time.time() - started:.0f}s", flush=True)


if __name__ == "__main__":
    main()

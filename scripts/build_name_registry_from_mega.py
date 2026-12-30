#!/usr/bin/env python
"""
Строит реестр канонических названий (клиент/бренд) из эталонных файлов.

Источник: корень вроде D:\\MEGA (или Linux-путь), где в папках по месяцам
лежат фото/видео с каноническими названиями. Имя файла в большинстве случаев
не несёт смысла — каноническое название извлекается OCR через vision-модель
Ollama (по умолчанию 2B) из видимого текста на изображении/кадре видео.
Результат пишется в PostgreSQL (`name_registry`) и может использоваться
этапом «Уточнение» как ориентир.

Режим записи (безопасный):
    - --dry-run: прогон OCR и запись в ТЕСТОВУЮ БД (staging), без миграции в основную.
    - --dry-run --promote: то же, но при успехе автоматически мигрирует name_registry
      из тестовой БД в основную.
    - --promote-only: только миграция уже собранных данных test -> main (без OCR).
    - --no-write: вообще без записи в БД (быстрый smoke/проверка).

Использование:
    # 1) dry-run: пишет в тестовую БД
    python scripts/build_name_registry_from_mega.py --root /home/alexice/Desktop/MEGA --model qwen3-vl:2b --dry-run --limit 20 --apply-schema
    # 2) полный dry-run в тестовую БД
    python scripts/build_name_registry_from_mega.py --root /home/alexice/Desktop/MEGA --model qwen3-vl:2b --dry-run --apply-schema
    # 3) при успехе — миграция в основную (или добавить --promote к шагу 2)
    python scripts/build_name_registry_from_mega.py --promote-only --test-db photobase_ingest_test --main-db photobase

Требования:
    - доступ к БД проекта (как обычные скрипты: читает ~/.config/scene-fingerprint.env)
    - для OCR: запущенный Ollama с vision-моделью (можно 2B)
    - для видео: ffmpeg (опционально; без него видео без OCR пропускаются)
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app.ingest.database import _conn_params  # noqa: E402
from app.refine.logic import skeleton  # noqa: E402
import psycopg  # noqa: E402

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}
VIDEO_EXTS = {".mp4", ".mov", ".avi", ".mkv", ".m4v", ".3gp", ".webm"}

MONTH_NAMES = {
    # ru
    "январь", "февраль", "март", "апрель", "май", "июнь",
    "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь",
    # ru genitive/common folder variants
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
    # en
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
    # numeric
    "01", "02", "03", "04", "05", "06", "07", "08", "09", "10", "11", "12",
    "1", "2", "3", "4", "5", "6", "7", "8", "9",
}

DEFAULT_MODEL = os.getenv("MEGA_OCR_MODEL", "qwen3-vl:2b")
DEFAULT_OLLAMA = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
DEFAULT_TIMEOUT = float(os.getenv("MEGA_OCR_TIMEOUT", "120"))

PROMPT = """Ты читаешь фото/кадр рекламного носителя.
Верни ТОЛЬКО JSON без пояснений:
{"client": "...", "brand": "...", "text": "..."}
Где client/brand — названия как написаны на изображении (каноническое написание).
Если чего-то нет, ставь пустую строку. text — главное видимое текстовое название/слоган одной строкой.
Не выдумывай."""


def _log(msg: str) -> None:
    print(msg, flush=True)


def is_month_folder(name: str) -> bool:
    n = name.strip().lower()
    if n in MONTH_NAMES:
        return True
    # "01 Январь", "Январь 2026", "2026-01", "01_январь"
    for token in re.split(r"[\s._\-]+", n):
        if token in MONTH_NAMES:
            return True
    return False


def iter_media(root: Path, *, only_month_folders: bool = True) -> list[Path]:
    files: list[Path] = []
    if only_month_folders:
        month_dirs = [p for p in sorted(root.iterdir()) if p.is_dir() and is_month_folder(p.name)]
        if not month_dirs:
            # fallback: maybe root itself contains month folders deeper (one level)
            month_dirs = [p for p in sorted(root.rglob("*")) if p.is_dir() and is_month_folder(p.name)]
        roots = month_dirs
        if not roots:
            _log(f"Папки с названиями месяцев не найдены в {root}.")
            _log("Нужны папки вида 'Январь', 'Февраль', ... / 'January'... / '01'...'12'.")
            _log("Ничего не сканирую (чтобы не брать лишнее). Используйте --all-folders для явного обхода всего корня.")
            return []
    else:
        roots = [root]

    seen: set[Path] = set()
    for base in roots:
        for path in sorted(base.rglob("*")):
            if not path.is_file():
                continue
            if path.suffix.lower() not in IMAGE_EXTS | VIDEO_EXTS:
                continue
            if path in seen:
                continue
            seen.add(path)
            files.append(path)
    return files


def name_from_filename(path: Path) -> str:
    """Достаёт человекочитаемое имя из имени файла."""
    stem = path.stem
    # убираем типичные префиксы дат/индексов в начале: "май 25 - ...", "IMG_1234"
    s = stem.replace("_", " ").strip()
    # "месяц день - название" / "дата - название"
    m = re.split(r"\s[-–—]\s", s, maxsplit=1)
    if len(m) == 2 and len(m[1].strip()) >= 2:
        s = m[1].strip()
    # убираем копии/служебные хвосты
    s = re.sub(r"\s*\(\d+\)\s*$", "", s).strip()
    s = re.sub(r"\s+", " ", s).strip()
    return s


def is_useful_name(name: str) -> bool:
    n = skeleton(name)
    if len(n) < 2:
        return False
    # отбрасываем чисто служебные имена
    if re.fullmatch(r"(img|dsc|pxl|vid|video|photo|screenshot)[ _-]?\d*", name.strip().lower()):
        return False
    if re.fullmatch(r"\d+", n):
        return False
    return True


def _post_json(url: str, payload: dict, timeout: float) -> dict:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def ollama_ocr_image(image_path: Path, *, model: str, ollama_url: str, timeout: float) -> dict:
    raw = image_path.read_bytes()
    b64 = base64.b64encode(raw).decode("ascii")
    payload = {
        "model": model,
        "stream": False,
        "format": "json",
        "messages": [
            {
                "role": "user",
                "content": PROMPT,
                "images": [b64],
            }
        ],
        "options": {"temperature": 0},
    }
    last_err = None
    for endpoint in ("/api/chat", "/api/generate"):
        try:
            if endpoint == "/api/chat":
                resp = _post_json(ollama_url + endpoint, payload, timeout)
                content = ((resp.get("message") or {}).get("content") or "").strip()
            else:
                gen_payload = {
                    "model": model,
                    "stream": False,
                    "format": "json",
                    "prompt": PROMPT,
                    "images": [b64],
                    "options": {"temperature": 0},
                }
                resp = _post_json(ollama_url + endpoint, gen_payload, timeout)
                content = (resp.get("response") or "").strip()
            return _parse_ocr_json(content)
        except Exception as exc:  # noqa: BLE001
            last_err = exc
    raise RuntimeError(f"OCR failed: {last_err}")


def _parse_ocr_json(content: str) -> dict:
    content = (content or "").strip()
    if not content:
        return {"client": "", "brand": "", "text": ""}
    # иногда модель оборачивает в ```json
    content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.S).strip()
    try:
        obj = json.loads(content)
    except Exception:
        # попытка вытащить объект
        m = re.search(r"\{.*\}", content, flags=re.S)
        if not m:
            return {"client": "", "brand": "", "text": content[:500]}
        obj = json.loads(m.group(0))
    if not isinstance(obj, dict):
        return {"client": "", "brand": "", "text": ""}
    return {
        "client": str(obj.get("client") or "").strip(),
        "brand": str(obj.get("brand") or "").strip(),
        "text": str(obj.get("text") or "").strip(),
    }


def extract_video_frame(video_path: Path) -> Path | None:
    """Возвращает путь к временному jpg-кадру или None."""
    tmp = Path(tempfile.mkstemp(suffix=".jpg", prefix="mega_frame_")[1])
    try:
        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-y", "-i", str(video_path),
            "-frames:v", "1", "-q:v", "3",
            str(tmp),
        ]
        subprocess.run(cmd, check=True, timeout=60)
        if tmp.exists() and tmp.stat().st_size > 0:
            return tmp
    except Exception:
        pass
    try:
        tmp.unlink(missing_ok=True)
    except Exception:
        pass
    return None


def connect_db(dbname: str | None = None):
    """Connect to a specific DB name (defaults to env INGEST_DB_NAME)."""
    params = dict(_conn_params())
    if dbname:
        params["dbname"] = dbname
    conn = psycopg.connect(**params)
    conn.autocommit = False
    return conn


def _default_main_db(test_db: str) -> str:
    env = os.getenv("MAIN_DB_NAME") or os.getenv("INGEST_MAIN_DB_NAME")
    if env:
        return env.strip()
    if test_db.endswith("_test"):
        return test_db[: -len("_test")]
    if test_db.endswith("_ingest_test"):
        return test_db.replace("_ingest_test", "_ingest")
    return "photobase"


def migrate_registry(*, src_db: str, dst_db: str, apply_schema: bool = True) -> dict:
    """
    Copy name_registry rows from src_db (test) to dst_db (main).

    Идемпотентно: upsert по (kind, name_norm), каноническое имя берётся
    более длинное/свежее (как в upsert_name).
    """
    stats = {"src_rows": 0, "upserted": 0}
    with connect_db(src_db) as src_conn:
        with src_conn.cursor() as src_cur:
            src_cur.execute(
                """
                SELECT kind, name, name_norm, source, source_path, ocr_model, ocr_raw, confidence
                FROM public.name_registry
                ORDER BY id
                """
            )
            rows = src_cur.fetchall()
    stats["src_rows"] = len(rows)
    if not rows:
        return stats

    with connect_db(dst_db) as dst_conn:
        if apply_schema:
            ensure_schema(dst_conn)
            dst_conn.commit()
        with dst_conn.cursor() as dst_cur:
            for row in rows:
                kind, name, name_norm, source, source_path, ocr_model, ocr_raw, confidence = row
                dst_cur.execute(
                    """
                    INSERT INTO name_registry (kind, name, name_norm, source, source_path, ocr_model, ocr_raw, confidence, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
                    ON CONFLICT (kind, name_norm) DO UPDATE SET
                        name = CASE
                            WHEN length(EXCLUDED.name) >= length(name_registry.name) THEN EXCLUDED.name
                            ELSE name_registry.name
                        END,
                        source = EXCLUDED.source,
                        source_path = COALESCE(EXCLUDED.source_path, name_registry.source_path),
                        ocr_model = COALESCE(EXCLUDED.ocr_model, name_registry.ocr_model),
                        ocr_raw = COALESCE(EXCLUDED.ocr_raw, name_registry.ocr_raw),
                        confidence = COALESCE(EXCLUDED.confidence, name_registry.confidence),
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (kind, name, name_norm, source, source_path, ocr_model, ocr_raw, confidence),
                )
                stats["upserted"] += 1
        dst_conn.commit()
    return stats


def ensure_schema(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS name_registry (
                id          BIGSERIAL PRIMARY KEY,
                kind        TEXT NOT NULL CHECK (kind IN ('client', 'brand', 'unknown')),
                name        TEXT NOT NULL,
                name_norm   TEXT NOT NULL,
                source      TEXT NOT NULL DEFAULT 'mega_ocr',
                source_path TEXT,
                ocr_model   TEXT,
                ocr_raw     TEXT,
                confidence  REAL,
                created_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT name_registry_kind_norm_uniq UNIQUE (kind, name_norm)
            )
            """
        )
        cur.execute("CREATE INDEX IF NOT EXISTS idx_name_registry_norm ON name_registry (name_norm)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_name_registry_kind ON name_registry (kind)")


def upsert_name(conn, *, kind: str, name: str, source: str, source_path: str, ocr_model: str | None, ocr_raw: str | None, confidence: float | None) -> bool:
    norm = skeleton(name)
    if not norm or not is_useful_name(name):
        return False
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO name_registry (kind, name, name_norm, source, source_path, ocr_model, ocr_raw, confidence, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
            ON CONFLICT (kind, name_norm) DO UPDATE SET
                name = CASE
                    WHEN length(EXCLUDED.name) >= length(name_registry.name) THEN EXCLUDED.name
                    ELSE name_registry.name
                END,
                source = EXCLUDED.source,
                source_path = COALESCE(EXCLUDED.source_path, name_registry.source_path),
                ocr_model = COALESCE(EXCLUDED.ocr_model, name_registry.ocr_model),
                ocr_raw = COALESCE(EXCLUDED.ocr_raw, name_registry.ocr_raw),
                confidence = COALESCE(EXCLUDED.confidence, name_registry.confidence),
                updated_at = CURRENT_TIMESTAMP
            """,
            (kind, name.strip(), norm, source, source_path, ocr_model, ocr_raw, confidence),
        )
    return True


def detect_kind_from_path(path: Path) -> str:
    # эвристика: если имя файла/папки содержит маркеры, можно уточнить; по умолчанию unknown
    return "unknown"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=os.getenv("MEGA_ROOT", r"D:\MEGA"), help="Корень MEGA (Windows или Linux путь)")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="Ollama vision-модель для OCR (например qwen3-vl:2b)")
    parser.add_argument("--ollama-url", default=DEFAULT_OLLAMA, help="Базовый URL Ollama")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="Таймаут OCR на файл, сек")
    parser.add_argument("--limit", type=int, default=0, help="Обработать не больше N файлов (0 = все)")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Dry-run: писать результат в ТЕСТОВУЮ БД (staging), без миграции в основную",
    )
    parser.add_argument(
        "--no-write",
        action="store_true",
        help="Вообще не писать в БД (только OCR/разбор, без staging)",
    )
    parser.add_argument("--no-ocr", action="store_true", help="Не запускать OCR, брать только имена файлов")
    parser.add_argument("--apply-schema", action="store_true", help="Создать таблицу name_registry перед работой")
    parser.add_argument(
        "--all-folders",
        action="store_true",
        help="Сканировать все папки, а не только папки-месяцы (по умолчанию берутся только месяцы)",
    )
    parser.add_argument(
        "--test-db",
        default=os.getenv("INGEST_DB_NAME", "photobase_ingest_test"),
        help="Тестовая/стейджинг БД для dry-run записи (по умолчанию INGEST_DB_NAME)",
    )
    parser.add_argument(
        "--main-db",
        default=None,
        help="Основная БД для миграции после успеха (по умолчанию: MAIN_DB_NAME или имя тестовой БД без _test)",
    )
    parser.add_argument(
        "--promote",
        action="store_true",
        help="После успешного прогона мигрировать name_registry из тестовой БД в основную",
    )
    parser.add_argument(
        "--promote-only",
        action="store_true",
        help="Только мигрировать name_registry из тестовой БД в основную (без OCR)",
    )
    args = parser.parse_args()

    test_db = args.test_db
    main_db = args.main_db or _default_main_db(test_db)

    if args.promote_only:
        _log(f"Миграция name_registry: {test_db} -> {main_db}")
        mig = migrate_registry(src_db=test_db, dst_db=main_db, apply_schema=True)
        _log(f"Миграция завершена: {mig}")
        return 0

    root = Path(args.root)
    if not root.exists():
        # частые Linux-варианты
        candidates = [
            Path("/home/alexice/Desktop/MEG"),
            Path("/home/alexice/Desktop/MEGA"),
            Path("/mnt/mega"),
            Path("/media/MEGA"),
        ]
        found = next((p for p in candidates if p.exists()), None)
        if found is None:
            _log(f"Корень не найден: {root}")
            _log("Укажите --root с реальным путём к MEGA (например /mnt/... или D:\\MEGA на Windows).")
            return 2
        _log(f"Корень {root} не найден, использую: {found}")
        root = found

    files = iter_media(root, only_month_folders=not args.all_folders)
    if args.limit and args.limit > 0:
        files = files[: args.limit]
    _log(f"Файлов к обработке: {len(files)} (root={root})")

    # Режим записи:
    # - --no-write: вообще не писать в БД
    # - --dry-run (по запросу): писать в ТЕСТОВУЮ БД
    # - обычный запуск: тоже писать в ТЕСТОВУЮ БД (безопасный staging), миграция в основную только с --promote
    write_db = not args.no_write
    target_db = test_db if write_db else None

    conn = None
    if write_db:
        _log(f"Запись в тестовую БД (staging): {target_db}")
        conn = connect_db(target_db)
        if args.apply_schema:
            ensure_schema(conn)
            conn.commit()
            _log("Схема name_registry проверена/создана.")
    else:
        _log("Режим --no-write: запись в БД отключена.")

    stats = {"files": 0, "ocr_ok": 0, "ocr_err": 0, "names_saved": 0, "skipped": 0}
    fatal_err = None
    try:
        for i, path in enumerate(files, 1):
            stats["files"] += 1
            rel = str(path.relative_to(root)) if path.is_relative_to(root) else str(path)
            filename_name = name_from_filename(path)
            ocr = {"client": "", "brand": "", "text": ""}
            ocr_raw = None
            ocr_ok = False

            do_ocr = (not args.no_ocr) and (path.suffix.lower() in IMAGE_EXTS | VIDEO_EXTS)
            frame_tmp = None
            try:
                if do_ocr:
                    img_path = path
                    if path.suffix.lower() in VIDEO_EXTS:
                        frame_tmp = extract_video_frame(path)
                        if frame_tmp is None:
                            do_ocr = False
                        else:
                            img_path = frame_tmp
                    if do_ocr:
                        try:
                            ocr = ollama_ocr_image(img_path, model=args.model, ollama_url=args.ollama_url, timeout=args.timeout)
                            ocr_raw = json.dumps(ocr, ensure_ascii=False)
                            ocr_ok = True
                            stats["ocr_ok"] += 1
                        except Exception as exc:  # noqa: BLE001
                            stats["ocr_err"] += 1
                            if i <= 20 or i % 100 == 0:
                                _log(f"[{i}/{len(files)}] OCR ошибка {rel}: {exc}")
            finally:
                if frame_tmp is not None:
                    try:
                        frame_tmp.unlink(missing_ok=True)
                    except Exception:
                        pass

            # Собираем кандидатов (канонические названия).
            # Важно: имя файла в большинстве случаев НЕ несёт смысла, поэтому
            # каноническое название берём из OCR (видимый текст на фото/кадре),
            # а имя файла сохраняем только как source_path для трассировки.
            candidates: list[tuple[str, str, float | None]] = []  # (kind, name, confidence)
            if ocr.get("brand"):
                candidates.append(("brand", ocr["brand"], 0.9 if ocr_ok else None))
            if ocr.get("client"):
                candidates.append(("client", ocr["client"], 0.9 if ocr_ok else None))
            if ocr.get("text") and not ocr.get("brand") and not ocr.get("client"):
                candidates.append(("unknown", ocr["text"], 0.7 if ocr_ok else None))

            saved_here = 0
            for kind, name, conf in candidates:
                if not is_useful_name(name):
                    continue
                if not write_db:
                    saved_here += 1
                    continue
                if conn is None:
                    continue
                if upsert_name(
                    conn,
                    kind=kind,
                    name=name,
                    source="mega_ocr" if ocr_ok else "mega_filename",
                    source_path=rel,
                    ocr_model=args.model if ocr_ok else None,
                    ocr_raw=ocr_raw if ocr_ok else None,
                    confidence=conf,
                ):
                    saved_here += 1

            if saved_here:
                stats["names_saved"] += saved_here
            else:
                stats["skipped"] += 1

            if write_db and conn is not None and i % 50 == 0:
                conn.commit()
                _log(f"[{i}/{len(files)}] сохранено_имён={stats['names_saved']} ocr_ok={stats['ocr_ok']} ocr_err={stats['ocr_err']}")

        if write_db and conn is not None:
            conn.commit()
    except Exception as exc:  # noqa: BLE001
        fatal_err = exc
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        _log(f"ОШИБКА: {exc}")
    finally:
        if conn is not None:
            conn.close()

    mode = "no-write" if not write_db else f"staging-db={target_db}"
    _log("Готово: " + ", ".join(f"{k}={v}" for k, v in stats.items()) + f" ({mode})")
    _log("Таблица: public.name_registry (kind, name, name_norm, source, source_path, ocr_model, ocr_raw).")
    _log("Этап 'Уточнение' может использовать name_norm как ориентир для канонических названий.")

    if fatal_err is not None:
        return 1

    # Миграция в основную БД: по явному --promote (или --dry-run+--promote как один прогон)
    # Пользовательский сценарий: dry-run пишет в тестовую БД, при успехе — миграция в основную.
    if write_db and args.promote:
        _log(f"Успех: миграция name_registry из тестовой БД в основную: {test_db} -> {main_db}")
        try:
            mig = migrate_registry(src_db=test_db, dst_db=main_db, apply_schema=True)
            _log(f"Миграция в основную завершена: {mig}")
        except Exception as exc:  # noqa: BLE001
            _log(f"ОШИБКА миграции в основную БД ({main_db}): {exc}")
            _log("Данные сохранены в тестовой БД; миграцию можно повторить: --promote-only")
            return 1
    elif write_db and not args.promote:
        _log(f"Данные записаны в тестовую БД ({test_db}). Для миграции в основную запустите с --promote (или --promote-only).")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

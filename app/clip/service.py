"""CLIP-поиск похожих объявлений по кропам щитов (визуальная близость).

Индекс файловый, продуктовая зона ``data/clip/`` (SCENE_CLIP_ROOT):

- ``clip_index.faiss`` — IndexFlatIP, L2-нормализованные 512-d векторы
  (inner product == косинус);
- ``clip_meta.jsonl`` — строка на вектор: region_id, photo_id, crop_path;
  строка i соответствует вектору i индекса;
- ``index_info.json`` — модель, время сборки, число векторов.

Запрос по сохранённому region_id не требует модели: вектор достаётся из
индекса (IndexFlatIP.reconstruct). Модель openai/clip-vit-base-patch32
загружается лениво и только для поиска по загруженному файлу; всегда CPU —
GPU остаётся за DINO/QWEN (см. docs/clip_search.txt).
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from app.core.config import settings
from app.ingest.database import get_connection

CLIP_DIR = Path(os.getenv("SCENE_CLIP_ROOT", str(settings.data_dir / "clip")))
INDEX_FILE = CLIP_DIR / "clip_index.faiss"
META_FILE = CLIP_DIR / "clip_meta.jsonl"
INFO_FILE = CLIP_DIR / "index_info.json"
# Очередь реального времени: воркеры дописывают векторы новых кропов,
# сервис поглощает их при первом же поиске (docs/clip_search.txt §5).
PENDING_FILE = CLIP_DIR / "pending.jsonl"

MODEL_ID = "openai/clip-vit-base-patch32"
EMB_DIM = 512
UPLOAD_LIMIT_BYTES = 10 * 1024 * 1024

# Порог сброса поглощённого из pending на диск: векторы или секунды. До
# порога новые векторы живут только в памяти процесса (поиск их уже видит),
# pending-файл очищается только после успешной публикации — падение процесса
# ничего не теряет.
PERSIST_THRESHOLD_VECTORS = 100
PERSIST_INTERVAL_SEC = 600
# Стартовый пул кандидатов при дата-фильтре: ближайшие top_k могут не
# попасть в диапазон, поэтому ищем с запасом и режем после фильтрации;
# если запаса не хватило, пул удваивается до всего индекса
# (см. _collect_similar), иначе выдача оборвётся раньше настоящего конца.
DAYS_POOL_MULTIPLIER = 4
# Порог «самых похожих» совпадений, по которым определяется доминирующий
# клиент/бренд для ранжирования «Похожих» (score >= 0.95).
RERANK_TOP_SCORE = 0.95


def top_k_max() -> int:
    """Жёсткий потолок выдачи; поднимается той же настройкой при необходимости."""

    try:
        return max(1, int(os.getenv("SCENE_VISUAL_MAX_TOP_K", "10000")))
    except ValueError:
        return 10000


def top_k_default() -> int:
    """Сколько похожих объявлений показывать по умолчанию."""

    try:
        default = max(1, int(os.getenv("SCENE_VISUAL_TOP_K", "200")))
    except ValueError:
        default = 200

    return min(default, top_k_max())


# Абсолютный нижний пол сходства для «Похожих» (включая «Выбрать все»):
# ниже 0.75 не ищем и не показываем никогда.
MIN_SCORE_FLOOR = 0.75


def min_score() -> float:
    """
    Минимальное косинусное сходство выдачи «Похожих» (0..1).

    По умолчанию 0.75: показываем сразу всю выдачу до 0.75 включительно.
    На замере по QWEN-описаниям (18.12.2026) совпадение клиента/бренда:
    83% на 0.95-1.0, 74% на 0.90-0.95, 63% на 0.85-0.90, 48% на 0.80-0.85,
    35% на 0.75-0.80; ниже 0.75 выдача в основном шум и не показывается.
    SCENE_VISUAL_MIN_SCORE может только поднять порог; значения ниже 0.75
    (включая <=0) приводятся к жёсткому полу 0.75.
    """

    raw = os.getenv("SCENE_VISUAL_MIN_SCORE", "0.75")

    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = 0.75

    if value != value:  # NaN
        return 0.75

    return max(MIN_SCORE_FLOOR, min(1.0, value))


def resolve_top_k(value: int | None = None) -> int | None:
    """
    Явный top_k из запроса — как есть; None означает «без ограничения».

    Количество найденных похожих не режется настройкой/потолком: предел
    задаёт только явный параметр вызывающего (страница — ``limit``).
    """

    if value is None:
        return None

    return max(1, int(value))


def _page_params(
    top_k: int | None, limit: int | None, offset: int
) -> tuple[int, int | None]:
    """
    Смещение и размер страницы для ленивой подгрузки по скроллу.

    Размер None — вся оставшаяся выдача (ни limit, ни top_k не заданы).
    """

    return max(0, int(offset or 0)), resolve_top_k(
        limit if limit is not None else top_k
    )


def _similar_total(
    vector,
    days: int,
    *,
    exclude_photo_id: str | None = None,
) -> int | None:
    """
    Всего совпадений за период — для заголовка диалога «Похожие».

    Считаются только совпадения не ниже ``min_score()``: порог — часть
    выдачи, и total должен совпадать с её реальным концом. days>0 сужает
    подсчёт по дате съёмки (один запрос к БД по region_id найденных).
    Сбой — None (клиент покажет число загруженных строк).
    """

    available = len(_state.rows)
    if exclude_photo_id:
        available -= len(
            _state.by_photo_positions.get(str(exclude_photo_id), [])
        )
    available = max(0, available)
    if not available:
        return 0

    matches = _search(vector, available, exclude_photo_id=exclude_photo_id)
    if days <= 0:
        return len(matches)

    cutoff = (datetime.now() - timedelta(days=days)).date()
    try:
        dates = _taken_dates_by_region(
            [int(match["region_id"]) for match in matches]
        )
    except Exception:  # noqa: BLE001 - заголовок не должен ронять поиск
        return None

    total = 0
    for match in matches:
        taken = dates.get(int(match["region_id"]))
        if taken is not None and taken >= cutoff:
            total += 1
    return total

class ClipIndexUnavailable(RuntimeError):
    """Индекс не собран или повреждён — поиск невозможен."""


class _State:
    """Ленивый синглтон: индекс + мета грузятся при первом запросе."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.index = None
        self.rows: list[dict] = []
        self.by_region: dict[int, int] = {}
        # Первый кроп каждого фото (минимальный region_id встречается первым:
        # мета собирается ORDER BY region_id) — для поиска «Похожие» по фото.
        self.by_photo: dict[str, int] = {}
        # Все кропы фото по порядку: нужно, чтобы пропустить низкоприоритетный
        # щит (Sunlight) и искать по другому объявлению того же кадра.
        self.by_photo_positions: dict[str, list[int]] = {}
        self.info: dict = {}
        self.loaded = False
        # Поглощено из pending, но ещё не сброшено на диск.
        self.pending_absorbed = 0
        self.pending_first_ts: float | None = None

    def ensure(self) -> None:
        if self.loaded:
            return
        with self.lock:
            if self.loaded:
                return
            if not INDEX_FILE.is_file() or not META_FILE.is_file():
                # Пути наружу не раскрываем: только имя отсутствующего файла.
                raise ClipIndexUnavailable(
                    f"CLIP-индекс не собран: нет {INDEX_FILE.name} "
                    "(scripts/clip_rebuild.py)"
                )
            import faiss

            index = faiss.read_index(str(INDEX_FILE))
            rows: list[dict] = []
            by_region: dict[int, int] = {}
            by_photo: dict[str, int] = {}
            by_photo_positions: dict[str, list[int]] = {}
            with META_FILE.open(encoding="utf-8") as handle:
                for position, line in enumerate(handle):
                    line = line.strip()
                    if not line:
                        continue
                    row = json.loads(line)
                    rows.append(row)
                    by_region[int(row["region_id"])] = position
                    by_photo.setdefault(str(row["photo_id"]), position)
                    by_photo_positions.setdefault(
                        str(row["photo_id"]), []
                    ).append(position)
            if index.ntotal != len(rows):
                # Частично заменённые файлы после сбоя ребилда: поиск по
                # рассогласованному индексу даёт неверные region_id.
                raise ClipIndexUnavailable(
                    f"CLIP-индекс рассогласован: векторов {index.ntotal}, "
                    f"мета-строк {len(rows)} — пересоберите (scripts/clip_rebuild.py)"
                )
            info: dict = {}
            if INFO_FILE.is_file():
                try:
                    info = json.loads(INFO_FILE.read_text(encoding="utf-8"))
                except (ValueError, OSError):
                    info = {}
            self.index = index
            self.rows = rows
            self.by_region = by_region
            self.by_photo = by_photo
            self.by_photo_positions = by_photo_positions
            self.info = info
            self.loaded = True


_state = _State()


def _ensure_model():
    """CLIP-модель на CPU; импорт torch ленивый — только для поиска по файлу."""

    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    import torch
    from PIL import Image
    from transformers import CLIPModel, CLIPProcessor

    holder = getattr(_ensure_model, "_holder", None)
    if holder is not None:
        return holder

    with _state.lock:
        holder = getattr(_ensure_model, "_holder", None)
        if holder is not None:
            return holder

        model = CLIPModel.from_pretrained(MODEL_ID).to("cpu").eval()
        processor = CLIPProcessor.from_pretrained(MODEL_ID)
        holder = (model, processor, torch, Image)
        _ensure_model._holder = holder
        return holder


def embed_image(path: str | Path) -> list[float]:
    """L2-нормализованный 512-d вектор загруженного изображения."""

    model, processor, torch, Image = _ensure_model()
    with Image.open(path) as image:
        inputs = processor(images=image.convert("RGB"), return_tensors="pt")
    with torch.inference_mode():
        output = model.get_image_features(**inputs)
        # transformers 5.x: проекция в pooler_output.
        vector = getattr(output, "pooler_output", output)
        vector = vector[0]
    normalized = torch.nn.functional.normalize(vector, dim=-1)
    return [float(x) for x in normalized.tolist()]


def queue_region(
    region_id: int,
    photo_id: str,
    crop_path: str,
    vector: list[float],
) -> None:
    """Вектор нового кропа → pending-очередь (append под fcntl-lock).

    Вызывается из воркеров сразу после создания кропа; одиночный append
    защищён блокировкой, чтобы параллельные воркеры не перемешали строки.
    Ошибки не глотаются здесь — решение (продолжить детекцию) принимает
    вызывающий код.
    """

    import base64
    import fcntl

    import numpy as np

    raw = np.asarray(vector, dtype="<f4").tobytes()
    line = json.dumps(
        {
            "region_id": int(region_id),
            "photo_id": str(photo_id),
            "crop_path": str(crop_path),
            "vector": base64.b64encode(raw).decode("ascii"),
        },
        ensure_ascii=False,
    )
    CLIP_DIR.mkdir(parents=True, exist_ok=True)
    with PENDING_FILE.open("a", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        handle.write(line + "\n")
        handle.flush()
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _read_pending() -> tuple[list[dict], int]:
    """Строки pending-файла и конечное смещение (для вычёркивания)."""

    if not PENDING_FILE.is_file():
        return [], 0

    items: list[dict] = []
    with PENDING_FILE.open("rb") as handle:
        data = handle.read()
        end_offset = handle.tell()

    for line in data.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            items.append(json.loads(line))
        except ValueError:
            continue  # битая строка от сбоя записи — просто пропустить

    return items, end_offset


def _consume_pending_prefix(end_offset: int) -> None:
    """Вычеркнуть поглощённый префикс pending-файла, сохранив новые строки."""

    import fcntl

    if not PENDING_FILE.is_file() or end_offset <= 0:
        return

    with PENDING_FILE.open("r+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            if size > end_offset:
                handle.seek(end_offset)
                rest = handle.read()
                handle.seek(0)
                handle.truncate(0)
                handle.write(rest)
            else:
                handle.truncate(0)
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _persist_state_locked() -> None:
    """Сбросить текущее состояние индекса на диск. Lock _state уже держится."""

    import faiss
    import numpy as np
    from datetime import datetime as _dt, timezone as _tz

    CLIP_DIR.mkdir(parents=True, exist_ok=True)
    tmp_emb = CLIP_DIR / "clip_embeddings.tmp.npy"
    tmp_meta = CLIP_DIR / "clip_meta.jsonl.tmp"
    tmp_index = CLIP_DIR / "clip_index.faiss.tmp"
    tmp_info = CLIP_DIR / "index_info.json.tmp"

    # IndexFlat хранит сырые векторы: полная матрица достаётся одним вызовом.
    emb = _state.index.reconstruct_n(0, _state.index.ntotal)
    np.save(tmp_emb, emb)
    with tmp_meta.open("w", encoding="utf-8") as handle:
        for row in _state.rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    faiss.write_index(_state.index, str(tmp_index))
    info = {
        **_state.info,
        "model": _state.info.get("model", MODEL_ID),
        "built_at": _dt.now(_tz.utc).isoformat(timespec="seconds"),
        "vectors": int(_state.index.ntotal),
        "mode": "live-append",
    }
    tmp_info.write_text(
        json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    os.replace(tmp_emb, CLIP_DIR / "clip_embeddings.npy")
    os.replace(tmp_meta, META_FILE)
    os.replace(tmp_index, INDEX_FILE)
    os.replace(tmp_info, INFO_FILE)


def _absorb_pending() -> None:
    """Догнать pending-очередь: в память сразу, на диск — порогом.

    Идемпотентно по region_id: повторные строки пропускаются, поэтому сбой
    между поглощением и публикацией безопасен — при следующем заходе строки
    просто пропустятся, а pending очищается только после успешной записи
    файлов индекса на диск.
    """

    if not PENDING_FILE.is_file():
        return

    import base64

    import numpy as np

    try:
        _state.ensure()
    except ClipIndexUnavailable:
        # Индекса нет — пусть ночной ребилд собирает с нуля.
        return

    items, end_offset = _read_pending()
    if not items:
        return

    with _state.lock:
        fresh_rows: list[dict] = []
        fresh_vecs: list[np.ndarray] = []

        for item in items:
            try:
                region_id = int(item["region_id"])
            except (KeyError, TypeError, ValueError):
                continue
            if region_id in _state.by_region:
                continue
            try:
                vec = np.frombuffer(
                    base64.b64decode(item["vector"]), dtype="<f4"
                ).astype("float32")
            except (KeyError, ValueError):
                continue
            if vec.shape[0] != int(_state.index.d):
                continue
            fresh_rows.append(
                {
                    "region_id": region_id,
                    "photo_id": str(item.get("photo_id") or ""),
                    "crop_path": str(item.get("crop_path") or ""),
                }
            )
            fresh_vecs.append(vec)

        if not fresh_rows:
            if _state.pending_absorbed == 0:
                # В файле только строки, уже лежащие в индексе на диске
                # (пережиток сбоя между публикацией и вычёркиванием):
                # можно безопасно вычеркнуть.
                _consume_pending_prefix(end_offset)
            return

        _state.index.add(np.stack(fresh_vecs))
        base_position = len(_state.rows)
        for offset, row in enumerate(fresh_rows):
            position = base_position + offset
            _state.rows.append(row)
            _state.by_region[row["region_id"]] = position
            _state.by_photo.setdefault(row["photo_id"], position)
            _state.by_photo_positions.setdefault(row["photo_id"], []).append(
                position
            )

        _state.pending_absorbed += len(fresh_rows)
        if _state.pending_first_ts is None:
            _state.pending_first_ts = time.time()

        if not _persist_if_due_locked():
            return
        _consume_pending_prefix(end_offset)


def _persist_if_due_locked() -> bool:
    """Сброс на диск по порогу; False = пока рано или сброс не удался.

    Вызывается с уже захваченным lock _state. Отдельно обрабатывает случай
    «новых строк нет, но память уже содержит непublished векторы» — без этого
    хвост очереди мог бы не сбрасываться, пока не придёт следующий кроп.
    """

    now = time.time()
    due = (
        _state.pending_absorbed >= PERSIST_THRESHOLD_VECTORS
        or (
            _state.pending_absorbed > 0
            and _state.pending_first_ts is not None
            and now - _state.pending_first_ts >= PERSIST_INTERVAL_SEC
        )
    )
    if not due:
        return False

    try:
        _persist_state_locked()
    except Exception:  # noqa: BLE001 - поиск живёт в памяти и так
        return False

    _state.pending_absorbed = 0
    _state.pending_first_ts = None
    return True


def _search(vector, top_k: int, *, exclude_photo_id: str | None = None) -> list[dict]:
    """Косинусный поиск по индексу; меты строки маппятся на результат.

    Результаты ниже ``min_score()`` отбрасываются: FAISS отдаёт их по
    убыванию сходства, поэтому на первом же промахе можно остановиться.
    """

    import numpy as np

    threshold = min_score()
    _state.ensure()
    with _state.lock:
        query = np.asarray(vector, dtype="float32")[None, :]
        # Запас на сам запрос и на все кропы исключаемого фото: у фото
        # бывает несколько щитов, и одного слота не хватает — выдача
        # приходила короче запрошенной страницы.
        extra = 1
        if exclude_photo_id is not None:
            extra += len(
                _state.by_photo_positions.get(str(exclude_photo_id), [])
            )
        scores, hits = _state.index.search(query, max(1, top_k) + extra)

    matches: list[dict] = []
    for score, position in zip(scores[0].tolist(), hits[0].tolist()):
        if threshold > 0 and float(score) + 1e-6 < threshold:
            break
        if position < 0 or position >= len(_state.rows):
            continue
        row = _state.rows[position]
        if exclude_photo_id is not None and str(row.get("photo_id")) == exclude_photo_id:
            continue
        matches.append(
            {
                "region_id": int(row["region_id"]),
                "photo_id": str(row["photo_id"]),
                "crop_path": str(row.get("crop_path") or ""),
                "score": round(float(score), 4),
            }
        )
        if len(matches) >= top_k:
            break
    return matches


def _desc_tokens(text: object) -> set[str]:
    """
    Токены доминирующего QWEN-описания (первый кроп, до склейки « | »).

    photo_qwen.description — все описания кропов через « | »; для
    приоритета берём доминирующее (кроп с наибольшим щитом).
    """

    import re

    dominant = str(text or "").split(" | ", 1)[0]
    return {
        word[:6]
        for word in re.findall(r"[a-zа-яё0-9]+", dominant.lower())
        if len(word) >= 3
    }


def _jaccard(left: set[str], right: set[str]) -> float:
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def _dominant_qwen_fields(
    matches: list[dict], *, min_score: float = 0.95, top_n: int = 10
) -> dict:
    """
    Доминирующие клиент/бренд по первым (самым похожим) фото.

    Ориентир — первые top_n совпадений с score >= min_score: по ним считаем
    самый частый клиент и бренд. Остальные бренды/клиенты при ранжировании
    понижаются. Описание/теги не участвуют (клиент/бренд в приоритете).
    При отсутствии кандидатов — пустые поля.
    """

    from collections import Counter

    clients: Counter[str] = Counter()
    brands: Counter[str] = Counter()
    seen = 0
    for match in matches:
        if float(match.get("score") or 0.0) < min_score:
            continue
        seen += 1
        if seen > top_n:
            break
        client = _compact_name(match.get("client"))
        brand = _compact_name(match.get("brand"))
        if client:
            clients[client] += 1
        if brand:
            brands[brand] += 1

    return {
        "client": clients.most_common(1)[0][0] if clients else "",
        "brand": brands.most_common(1)[0][0] if brands else "",
        "description": set(),
        "category": "",
    }


def _qwen_priority(match: dict, query: dict) -> tuple[int, int, float]:
    """
    Ключ приоритета совпадения по доминирующему QWEN-описанию.

    Доминирующий бренд/клиент берётся по первым похожим фото; совпадения с ним
    поднимаются, а совпадения с другим известным брендом/клиентом понижаются
    ниже неизвестных. Внутри группы — прежний порядок CLIP по убыванию сходства.
    """

    match_client = _compact_name(match.get("client"))
    match_brand = _compact_name(match.get("brand"))
    query_client = str(query.get("client") or "")
    query_brand = str(query.get("brand") or "")

    client_match = bool(query_client and match_client == query_client)
    brand_match = bool(query_brand and match_brand == query_brand)

    # бренд весомее клиента: оба = 3, бренд = 2, клиент = 1, неизвестно = 0
    name_tier = (2 if brand_match else 0) + (1 if client_match else 0)

    # Доминирующий известен, но у совпадения другой известный бренд/клиент —
    # понижаем ниже неизвестных (но не ломаем описание-тайбрейк).
    if name_tier == 0 and (query_brand or query_client):
        has_other_known = bool(
            (query_brand and match_brand and not brand_match)
            or (query_client and match_client and not client_match)
        )
        if has_other_known:
            name_tier = -1

    overlap = _jaccard(
        query.get("description") or set(),
        _desc_tokens(match.get("description")),
    )
    # «То же описание» — высокая близость формулировки кампании.
    description_match = 1 if overlap >= 0.5 else 0
    return (-name_tier, -description_match, -float(match.get("score") or 0.0))


def _rank_by_qwen(matches: list[dict], query: dict) -> list[dict]:
    """Стабильная сортировка: QWEN-приоритет → CLIP-сходство."""

    if not query or not (
        query.get("client")
        or query.get("brand")
        or query.get("description")
    ):
        return matches

    return sorted(
        matches,
        key=lambda match: (
            *_qwen_priority(match, query),
            int(match.get("region_id") or 0),
        ),
    )


def _enrich(matches: list[dict]) -> list[dict]:
    """Адрес, поля QWEN и даты для найденных регионов (один запрос на батч)."""

    if not matches:
        return matches

    region_ids = [match["region_id"] for match in matches]
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT r.region_id, r.crop_index,
                       COALESCE(
                           ov.address_id,
                           (
                               SELECT af.address_id
                               FROM public.hybrid_results AS h
                               JOIN public.address_fingerprints AS af
                                 ON af.fingerprint_id = h.hybrid_final_id
                                AND af.active
                               WHERE h.photo_id = r.photo_id
                                 AND h.status = 'DONE'
                               ORDER BY h.finished_at DESC NULLS LAST,
                                        h.hybrid_run_id DESC
                               LIMIT 1
                           )
                       ) AS address_id,
                       ad.legal_address,
                       ad.simple_address,
                       q.brand,
                       q.client,
                       q.description,
                       q.category,
                       p.taken_at,
                       p.created_at
                FROM public.photo_regions AS r
                JOIN public.photos AS p
                      ON p.photo_id = r.photo_id
                LEFT JOIN public.photo_address_overrides AS ov
                       ON ov.photo_id = r.photo_id
                LEFT JOIN public.address_directory AS ad
                       ON ad.address_id = COALESCE(
                           ov.address_id,
                           (
                               SELECT af.address_id
                               FROM public.hybrid_results AS h
                               JOIN public.address_fingerprints AS af
                                 ON af.fingerprint_id = h.hybrid_final_id
                                AND af.active
                               WHERE h.photo_id = r.photo_id
                                 AND h.status = 'DONE'
                               ORDER BY h.finished_at DESC NULLS LAST,
                                        h.hybrid_run_id DESC
                               LIMIT 1
                           )
                       )
                LEFT JOIN public.photo_qwen AS q
                       ON q.photo_id = r.photo_id
                WHERE r.region_id = ANY(%s)
                """,
                (region_ids,),
            )
            rows = {int(row[0]): row for row in cur.fetchall()}

    for match in matches:
        row = rows.get(match["region_id"])
        if row is None:
            continue
        match.update(
            {
                "crop_index": int(row[1] or 0),
                "address_id": int(row[2]) if row[2] is not None else None,
                "address": row[3] or row[4],
                "brand": row[5],
                "client": row[6],
                "description": row[7],
                "category": row[8],
                # Даты съёмки и загрузки — для карточки «Похожие».
                "taken_at": _iso(row[9]),
                "created_at": _iso(row[10]),
            }
        )
    return matches


def _iso(value: object) -> str | None:
    """datetime → строка ISO (JSON-безопасно); None проходит насквозь."""

    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat(timespec="seconds")
    return str(value)


def _collect_similar(
    vector,
    *,
    days: int,
    needed: int,
    exclude_photo_id: str | None = None,
    query_photo_id: str | None = None,
    rank: str = "client_brand",
) -> list[dict]:
    """
    Совпадения в порядке приоритета, обрезанные по дате съёмки.

    ``rank="client_brand"``: доминирующие клиент/бренд считаются по первым
    совпадениям score >= ``RERANK_TOP_SCORE`` (0.95), затем порядок задаёт
    совпадение клиента/бренда, внутри группы — CLIP-сходство. Пересортировка
    идёт по всему набору совпадений выше порога сходства независимо от
    offset/limit: иначе кандидат с тем же брендом, но чуть ниже по CLIP, не
    попал бы в пересортировку на первой странице, а при догрузке следующей
    страницы пул расширялся бы и сдвигал уже показанные карточки.

    ``rank="score"``: чистый порядок CLIP. Нужно ``needed`` кандидатов
    *после* дата-фильтра; стартовый пул — ``needed * DAYS_POOL_MULTIPLIER``,
    но если в нём оказалось меньше подходящих по дате, пул удваивается до
    всего индекса: иначе первая же страница с датами ложно сообщала
    «выдача исчерпана» (для недели по запросу PH_… так обрывалось на 41
    совпадении пула 244, хотя за период в индексе — тысячи кропов с
    меньшим сходством).
    """

    available = len(_state.rows)
    if exclude_photo_id is not None:
        available -= len(
            _state.by_photo_positions.get(str(exclude_photo_id), [])
        )
    available = max(0, available)
    needed = max(1, int(needed))
    rerank = rank != "score"

    if rerank:
        # Полный набор совпадений выше порога: приоритеты должны быть
        # одинаковыми на всех страницах и в «Выбрать все». Иначе при росте
        # offset пул расширяется, в него попадают дальние совпадения с
        # доминирующим клиентом/брендом, встают выше уже показанных карточек
        # и сдвигают страницы. Порог сходства отсекает хвост в `_search`, так
        # что это не весь индекс, а только реальные совпадения.
        pool = available
    else:
        # Дата-фильтр с расширением пула: иначе первая страница с датами
        # могла бы ложно сообщать «выдача исчерпана» (см. docstring).
        pool = needed if days <= 0 else min(
            available, max(needed, needed * DAYS_POOL_MULTIPLIER)
        )

    enriched_by_region: dict[int, dict] = {}

    while True:
        matches = _search(
            vector, pool, exclude_photo_id=exclude_photo_id
        )
        # Расширение пула повторяет прежний префикс выдачи: обогащаем в БД
        # только новые строки, иначе глубокая страница гоняет один и тот
        # же батч в БД на каждом удвоении.
        missing = [
            match
            for match in matches
            if match["region_id"] not in enriched_by_region
        ]
        for match in _enrich(missing):
            enriched_by_region[match["region_id"]] = match
        ordered = [
            enriched_by_region[match["region_id"]]
            for match in matches
            if match["region_id"] in enriched_by_region
        ]
        filtered = _filter_by_days(
            ordered,
            days,
            top_k=max(1, len(ordered)) if rerank else needed,
        )
        exhausted = pool >= available or len(matches) < pool
        if rerank:
            last_score = (
                float(matches[-1].get("score") or 0.0) if matches else 0.0
            )
            # Все совпадения с score >= 0.95 уже в пуле (следующий за ним
            # кандидат ниже порога) — можно определять доминирующие поля.
            top_complete = last_score < RERANK_TOP_SCORE
            enough = len(filtered) >= needed
            if exhausted or (enough and top_complete):
                top_ranked = [
                    match
                    for match in filtered
                    if float(match.get("score") or 0.0)
                    >= RERANK_TOP_SCORE
                ]
                query_fields = _dominant_qwen_fields(
                    top_ranked, min_score=RERANK_TOP_SCORE
                )
                if not (
                    query_fields.get("client")
                    or query_fields.get("brand")
                ):
                    # Нет доминирующего клиента/бренда среди топ-совпадений —
                    # оставляем чистый порядок по схожести.
                    return filtered[:needed]
                return _rank_by_qwen(filtered, query_fields)[:needed]
            pool = min(available, pool * 2)
            continue

        if (
            days <= 0
            or len(filtered) >= needed
            or exhausted
        ):
            return filtered
        pool = min(available, pool * 2)


def _filter_by_days(
    matches: list[dict], days: int, *, top_k: int
) -> list[dict]:
    """Оставить совпадения с датой съёмки в окне `days`; потом резать top_k."""

    if days <= 0:
        return matches[:top_k]

    cutoff = (datetime.now() - timedelta(days=days)).date()
    kept: list[dict] = []
    for match in matches:
        taken = match.get("taken_at")
        if not taken:
            continue  # без EXIF-даты в диапазон не попадает
        try:
            taken_date = datetime.fromisoformat(taken).date()
        except ValueError:
            continue
        if taken_date >= cutoff:
            kept.append(match)
        if len(kept) >= top_k:
            break
    return kept


def _taken_dates_by_region(region_ids: list[int]) -> dict[int, date]:
    """Даты съёмки кропов одним запросом (для серверного «Выбрать все»)."""

    if not region_ids:
        return {}

    dates: dict[int, date] = {}
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT r.region_id, p.taken_at
                FROM public.photo_regions AS r
                JOIN public.photos AS p ON p.photo_id = r.photo_id
                WHERE r.region_id = ANY(%s::int[])
                """,
                (region_ids,),
            )
            for region_id, taken in cur.fetchall():
                if isinstance(taken, datetime):
                    parsed = taken.date()
                elif isinstance(taken, date):
                    parsed = taken
                elif isinstance(taken, str) and taken:
                    try:
                        parsed = datetime.fromisoformat(taken).date()
                    except ValueError:
                        continue
                else:
                    continue
                dates[int(region_id)] = parsed
    return dates


def _all_ids_for_vector(
    vector,
    *,
    days: int,
    exclude_photo_id: str | None = None,
    query_photo_id: str | None = None,
    limit: int | None = None,
    rank: str = "client_brand",
) -> tuple[list[str], int]:
    """
    Совпадения по запросу за период в том же порядке, что и выдача
    «Похожих» (CLIP + приоритет доминирующего QWEN): photo_id без дублей
    (несколько кропов одного фото — один id).

    ``limit`` ограничивает выборку первыми N кропами-совпадениями —
    ровно теми, что уже показаны в сетке «Похожих» (загруженными
    страницами). None — все совпадения за период.

    Возвращает (photo_ids, total) — total здесь полное число
    кропов-совпадений за период, как в ``total`` постраничного поиска.
    """

    available = len(_state.rows)
    if exclude_photo_id is not None:
        available -= len(
            _state.by_photo_positions.get(str(exclude_photo_id), [])
        )
    if available <= 0:
        return [], 0

    ranked = _collect_similar(
        vector,
        days=days,
        needed=available,
        exclude_photo_id=exclude_photo_id,
        query_photo_id=query_photo_id,
        rank=rank,
    )
    total = len(ranked)
    if limit is not None:
        ranked = ranked[: max(0, int(limit))]

    photo_ids: list[str] = []
    seen: set[str] = set()
    for match in ranked:
        photo_id = str(match["photo_id"])
        if photo_id in seen:
            continue
        seen.add(photo_id)
        photo_ids.append(photo_id)
    return photo_ids, total

def all_similar_photo_ids(
    *,
    photo_id: str | None = None,
    region_id: int | None = None,
    days: int = 0,
    limit: int | None = None,
    rank: str = "client_brand",
) -> dict:
    """
    Серверное «Выбрать все» для диалога «Похожие»: photo_id совпадений
    за период. ``limit`` — сколько первых кропов-совпадений уже
    отображается в сетке (загружено страниц); выборка ограничивается
    ими, чтобы «Выбрать все» не отмечало невидимые карточки. Без
    ``limit`` — все совпадения до конца выдачи.
    """

    if (photo_id is None) == (region_id is None):
        raise ValueError("specify exactly one of photo_id, region_id")

    import numpy as np

    _absorb_pending()
    _state.ensure()

    if region_id is not None:
        position = _state.by_region.get(int(region_id))
        if position is None:
            raise KeyError(f"region {region_id} отсутствует в CLIP-индексе")
        query_id: dict = {"query_region_id": int(region_id)}
    else:
        positions = _state.by_photo_positions.get(str(photo_id))
        if not positions:
            raise KeyError(
                f"у фото {photo_id} нет кропов щитов в CLIP-индексе "
                "(нет детекции или индекс не пересобран)"
            )
        position = _photo_query_position(str(photo_id), positions)
        query_id = {"query_photo_id": str(photo_id)}

    with _state.lock:
        vector = _state.index.reconstruct(int(position))
    exclude_photo_id = str(_state.rows[position]["photo_id"])

    photo_ids, total = _all_ids_for_vector(
        np.asarray(vector, dtype="float32"),
        days=days,
        exclude_photo_id=exclude_photo_id,
        query_photo_id=exclude_photo_id,
        limit=limit,
        rank=rank,
    )
    return {
        "photo_ids": photo_ids,
        "count": len(photo_ids),
        "total": total,
        **query_id,
    }


def search_by_region(
    region_id: int,
    *,
    top_k: int | None = None,
    days: int = 0,
    offset: int = 0,
    limit: int | None = None,
    rank: str = "client_brand",
) -> dict:
    """Похожие кропы для сохранённого региона: модель не нужна."""

    import numpy as np

    _absorb_pending()
    _state.ensure()
    position = _state.by_region.get(int(region_id))
    if position is None:
        raise KeyError(f"region {region_id} отсутствует в CLIP-индексе")

    return _similar_for_row(
        position,
        top_k,
        days=days,
        offset=offset,
        limit=limit,
        rank=rank,
        query_region_id=int(region_id),
    )


def _compact_name(value: object) -> str:
    """«Sunlight» и «SUNLIGHT» → одна ключевая строка для сравнения списков."""

    return "".join(ch for ch in str(value or "").casefold() if ch.isalnum())


def _low_priority_keys() -> set[str]:
    """Названия с низким приоритетом выдачи (настройка QWEN); сбой — пусто."""

    try:
        from app.qwen.processor import low_priority_names

        return {
            key
            for name in low_priority_names()
            if (key := _compact_name(name))
        }
    except Exception:  # noqa: BLE001 — настройка не должна ломать поиск
        return set()


def _photo_query_position(photo_id: str, positions: list[int]) -> int:
    """
    Какой кроп фото станет запросом «Похожих».

    Обычно — первый (самый большой щит). Но если этот щит из списка «низкий
    приоритет» (Sunlight), поиск шёл бы по чужой рекламе, которая в карточке
    даже не показывается. Тогда берём следующий кроп того же фото, у которого
    название не из списка. Ошибки чтения настроек/БД возвращают первый кроп:
    поиск не должен падать из-за вспомогательной настройки.
    """

    if len(positions) <= 1:
        return positions[0]

    keys = _low_priority_keys()

    if not keys:
        return positions[0]

    region_ids = [int(_state.rows[position]["region_id"]) for position in positions]

    try:
        with get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT region_id, qwen_fields ->> 'client', qwen_fields ->> 'brand'
                FROM public.photo_regions
                WHERE region_id = ANY(%s)
                """,
                (region_ids,),
            )
            parsed = {
                int(row[0]): (row[1], row[2]) for row in cur.fetchall()
            }
    except Exception:  # noqa: BLE001 — без БД остаётся прежнее поведение
        return positions[0]

    for position, region_id in zip(positions, region_ids):
        client, brand = parsed.get(region_id, (None, None))

        if _compact_name(client) not in keys and _compact_name(brand) not in keys:
            return position

    return positions[0]


def search_by_photo(
    photo_id: str,
    *,
    top_k: int | None = None,
    days: int = 0,
    offset: int = 0,
    limit: int | None = None,
    rank: str = "client_brand",
) -> dict:
    """
    Похожие кропы для фото.

    Запрос — первый кроп, кроме случая, когда он низкоприоритетный: тогда
    берётся другой щит этого кадра (см. `_photo_query_position`).
    """

    _absorb_pending()
    _state.ensure()
    positions = _state.by_photo_positions.get(str(photo_id))

    if not positions:
        raise KeyError(
            f"у фото {photo_id} нет кропов щитов в CLIP-индексе "
            "(нет детекции или индекс не пересобран)"
        )

    position = _photo_query_position(str(photo_id), positions)

    return _similar_for_row(
        position,
        top_k,
        days=days,
        offset=offset,
        limit=limit,
        rank=rank,
        query_photo_id=str(photo_id),
    )


def _similar_for_row(
    position: int,
    top_k: int | None,
    *,
    days: int = 0,
    offset: int = 0,
    limit: int | None = None,
    rank: str = "client_brand",
    **query_id,
) -> dict:
    """Вектор строки из индекса → поиск с исключением самого фото."""

    import numpy as np

    with _state.lock:
        vector = _state.index.reconstruct(int(position))

    photo_id = str(_state.rows[position]["photo_id"])
    offset, size = _page_params(top_k, limit, offset)
    if size is None:
        # Без limit/top_k выдача не ограничивается.
        size = max(0, len(_state.rows) - offset)
    # +1 кандидат, чтобы отличить «конец выдачи» от полной страницы.
    # Та же кампания в других кадрах этого фото — шум для карточки
    # «Похожие»: исключаем всё фото запроса.
    filtered = _collect_similar(
        np.asarray(vector, dtype="float32"),
        days=days,
        needed=offset + size + 1,
        exclude_photo_id=photo_id,
        query_photo_id=photo_id,
        rank=rank,
    )
    page = filtered[offset : offset + size]
    # total — полное число совпадений по запросу за период, как будто
    # пагинация уже дошла до конца: страница лишь показывает их порциями
    # в порядке сходства, а _collect_similar гарантирует, что выдача
    # действительно достижима до самого конца (has_more честен).
    result = {
        "matches": page,
        "count": len(page),
        "total": _similar_total(
            np.asarray(vector, dtype="float32"),
            days,
            exclude_photo_id=photo_id,
        ),
        "offset": offset,
        "has_more": len(filtered) > offset + size,
        **query_id,
    }
    return result


def search_by_image(
    path: str | Path,
    *,
    top_k: int | None = None,
    days: int = 0,
    offset: int = 0,
    limit: int | None = None,
) -> dict:
    """Похожие кропы для загруженного изображения (кодирование на CPU)."""

    _absorb_pending()
    vector = embed_image(path)
    offset, size = _page_params(top_k, limit, offset)
    if size is None:
        size = max(0, len(_state.rows) - offset)
    filtered = _collect_similar(
        vector, days=days, needed=offset + size + 1
    )
    page = filtered[offset : offset + size]
    return {
        "query_image": str(path),
        "matches": page,
        "count": len(page),
        "total": _similar_total(vector, days),
        "offset": offset,
        "has_more": len(filtered) > offset + size,
    }


def status() -> dict:
    """Состояние индекса: число векторов, отставание от БД, сборка."""

    try:
        _absorb_pending()
        _state.ensure()
    except ClipIndexUnavailable:
        return {"available": False}

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT count(*) FROM public.photo_regions
                WHERE kind = 'billboard' AND crop_path IS NOT NULL
                """
            )
            db_regions = int(cur.fetchone()[0])

    return {
        "available": True,
        "vectors": len(_state.rows),
        "dim": int(_state.index.d),
        "model": _state.info.get("model", MODEL_ID),
        "built_at": _state.info.get("built_at"),
        "db_regions": db_regions,
        "min_score": min_score(),
        "top_k_default": top_k_default(),
        "top_k_max": top_k_max(),
        "stale": db_regions > len(_state.rows),
        # Поглощено из pending и ещё не сброшено на диск (наблюдаемость).
        "pending": _state.pending_absorbed,
    }

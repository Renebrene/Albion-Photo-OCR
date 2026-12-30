"""
Read-only API endpoints.

Authentication is optional (see app/api/auth.py): when SCENE_API_TOKENS is
unset, everything is open for local development. Read endpoints require the
"read" scope; original files require the "originals" scope.
"""

from __future__ import annotations

import json
import os
import re
import uuid
import shutil
import subprocess
from datetime import date as date_type
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path

from fastapi import (
    APIRouter,
    Body,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import FileResponse, StreamingResponse

from app import settings_store
from app.api import cache
from app.api import directory as directory_mod
from app.api import fingerprint_uploads
from app.api import fingerprints as fingerprints_mod
from app.api import file_access
from app.api import repository
from app.api import archive as archive_mod
from app.api import data as data_mod
from app.api import media_search
from app.clip import service as clip_service
from app.api import sources
from app.api import system as sysinfo
from app.api import upload as upload_mod
from app.api.auth import auth_enabled, require_scope, resolve_principal
from app.api.config import ORIGINALS_ROOTS, PREVIEW_ROOT, SOURCE_ROOTS
from app.ingest.integrity import SUPPORTED_EXTENSIONS
from app.core.errors import redact_paths
from app.core.layout import to_other_layout
from app.api.schemas import (
    AddressCreate,
    AddressFingerprintsRequest,
    AddressUpdate,
    ArbitrationOverloadsRequest,
    ArbitrationRunRequest,
    ArchiveRequest,
    AssistantReportRequest,
    AutomationTimerCreate,
    AutomationTimerUpdate,
    AutomationUpdate,
    PipelineProfileUpdate,
    ClientAliasRequest,
    CollectionCreate,
    CollectionMembersRequest,
    DinoBatchRequest,
    DinoSettingsUpdate,
    FingerprintAddressRequest,
    FingerprintBatchRequest,
    FingerprintBuildRequest,
    FingerprintUpdate,
    HybridRequest,
    HybridSettingsUpdate,
    LoginRequest,
    MediaLinkRequest,
    NlSearchRequest,
    OcrNumberRunRequest,
    OcrNumberSettingsUpdate,
    PhotoAddressRequest,
    PreviewBackfillRequest,
    QwenJobRequest,
    QwenTextUpdate,
    QwenModelRequest,
    QwenPeriodScanRequest,
    QwenRescanRequest,
    QwenSettingsUpdate,
    RefineSettingsUpdate,
    RefineRulesUpdate,
    RefinePreviewRequest,
    RefineApplyRequest,
    QwenPeriodScanRequest,
    QwenPeriodPreviewRequest,
    QwenSelectionRequest,
    QwenResetRequest,
    SavedSearchCreate,
    PipelineStartRequest,
    PipelineModeRequest,
    SearchQueryRequest,
    SourcePathRequest,
    SourceRunRequest,
    SelectionState,
    UserCreate,
    UserUpdate,
)
from app.qwen import processor as qwen
from app.qwen import database as qwen_db
from app.users import database as users_db
from app.users.security import has_password, verify_password
from app.dino import database as dino_db
from app.hybrid import database as hybrid_db
from app.jobs import automation
from app.jobs import database as jobs_db
from app.preview import formats as preview_formats
from app.preview.generator import build_preview_paths

public_router = APIRouter()
read_router = APIRouter(dependencies=[Depends(require_scope("read"))])
originals_router = APIRouter()
jobs_router = APIRouter()
collections_router = APIRouter()
searches_router = APIRouter()
addresses_router = APIRouter()
fingerprints_router = APIRouter()
uploads_router = APIRouter()
auth_router = APIRouter()
users_router = APIRouter()

PHOTO_ID_RE = re.compile(r"^PH_[0-9a-f]{24}$")

PREVIEW_SIZES = ("small", "middle")


def _validate_photo_id(photo_id: str) -> str:
    if not PHOTO_ID_RE.fullmatch(photo_id):
        # 404 (not 422) to avoid confirming whether an arbitrary id exists.
        raise HTTPException(status_code=404, detail="photo not found")
    return photo_id


def _date_params(
    date_from: date_type | None,
    date_to: date_type | None,
) -> tuple[str | None, str | None]:
    """ISO dates for SQL; an inverted range is swapped, not silently empty."""

    start = date_from.isoformat() if date_from else None
    end = date_to.isoformat() if date_to else None

    if start and end and start > end:
        start, end = end, start

    return start, end


def _union_values(first: list[str] | None, second: list[str]) -> list[str] | None:
    """Объединение двух наборов значений без дублей; пусто — None для SQL."""

    merged: list[str] = []

    for value in [*(first or []), *second]:
        if value and value not in merged:
            merged.append(value)

    return merged or None


def _address_in_values(item: dict, values: set[str]) -> bool:
    """
    Адрес строки панели входит в набор значений подборки.

    Новые подборки хранят `addr:<address_id>`, старые — идентификатор слепка,
    поэтому проверяются оба поля: и значение строки, и её слепки.
    """

    if item.get("address") in values:
        return True

    return any(value in values for value in item.get("fingerprints") or [])


@public_router.get("/health")
@public_router.get("/v1/health")
def health() -> dict:
    return {"status": "ok", "version": "0.1.0"}


def _service_address_value(value: object) -> bool:
    """Служебная строка панели адресов: корзина или её подкорзина."""

    text = str(value or "").strip().lower()

    if not text.startswith("addr:"):
        return False

    suffix = text.split(":", 1)[1]

    return (
        suffix == repository.REVIEW_ADDRESS_ID
        or suffix.split(":", 1)[0] == repository.UNRESOLVED_ADDRESS_ID
    )


@read_router.get("/v1/photos", response_model=None)
def list_photos(
    limit: int = Query(50, ge=1, le=100),
    # Курсор — base64 от {"v": ключ сортировки, "id": photo_id}. Лимит 64 остался
    # от старого формата (PH_… и rank:N), а новый на сортировке по имени файла
    # или адресу занимает до ~156 символов: второй запрос страницы падал с 422
    # («String should have at most 64 characters»), и грид вставал на первых 100
    # фото. Разбор курсора терпим к мусору (decode_cursor → None), поэтому
    # свободный верхний предел здесь только защищает от гигантских строк.
    cursor: str | None = Query(None, max_length=2048),
    q: str | None = Query(None, max_length=256),
    # `max_length` on a list query parameter limits the NUMBER of values.
    # The clients panel shows at most 100, so «Все» can send at most 100.
    address: list[str] | None = Query(None, max_length=1000),
    client: list[str] | None = Query(None, max_length=100),
    # Structured values chosen from the search suggestions. Matched exactly,
    # unlike the free-text `q` (which is deliberately a substring search).
    brand: str | None = Query(None, max_length=200),
    tag: str | None = Query(None, max_length=200),
    category: str | None = Query(None, max_length=200),
    date_from: date_type | None = Query(None),
    date_to: date_type | None = Query(None),
    date_mode: str = Query("upload", pattern="^(upload|capture)$"),
    # How address and client selections combine: union (join), or one facet
    # leads and the other refines inside it.
    combine: str = Query("union", pattern="^(union|address|client)$"),
    collection_id: int | None = Query(None, ge=1),
    ids: list[str] | None = Query(None, max_length=200),
    # AI-поиск хранит полный список совпадений в результате задания. Грид
    # передаёт только id задания: десятки тысяч photo_id не влезают в URL,
    # а сервер сам подставляет их в фильтр.
    nl_job_id: int | None = Query(None, ge=1),
    # Группа верхней панели (задание, п. 7): грид показывает только адреса
    # этой закладки. Значение короткое — ссылку можно передать коллеге.
    group: str | None = Query(
        None, pattern="^(screens|small|rostov|roads|cities)$"
    ),
    # Считать ли размер всей выборки. Счётчик нужен подписи «За период N фото»
    # и стоит секунды: его можно взять отдельным запросом, не задерживая грид.
    count: bool = Query(True),
    # Админ-фильтры: фото без номера OCR и фото без billboard-кропа.
    no_number: bool = Query(False),
    no_crop: bool = Query(False),
    # Фото без QWEN-описания (пустое или NULL description).
    no_description: bool = Query(False),
    request: Request = None,
    principal=Depends(require_scope("read")),
    sort: str = Query("photo_id"),
    order: str = Query("asc", pattern=r"^(asc|desc)$"),
):
    date_from, date_to = _date_params(date_from, date_to)

    # Админ-фильтры доступны только роли с settings:write (Администратор).
    if no_number or no_crop:
        from app.api import auth as auth_mod
        from app.api.config import SESSION_COOKIE

        req_principal = auth_mod.resolve_principal(
            request.headers.get("authorization") if request else None,
            request.cookies.get(SESSION_COOKIE) if request else None,
        )
        scopes = set((req_principal or {}).get("scopes") or set())
        allowed = not auth_mod.auth_enabled() or "*" in scopes or "settings:write" in scopes
        no_number = bool(no_number and allowed)
        no_crop = bool(no_crop and allowed)

    # Sort-ключ валидируем до обращения к репозиторию: repository.list_photos
    # отбрасывает неизвестный ключ как ValueError, а здесь ответ должен быть
    # 422, а не 500.
    if sort not in repository.SORT_KEYS:
        raise HTTPException(
            status_code=422,
            detail=f"unsupported sort key: {sort}",
        )

    # A collection belongs to its owner; asking for somebody else's yields an
    # empty page rather than 404, so the response does not reveal that the id
    # exists. Only photo collections are valid here: address/client
    # collections are applied through address/client values.
    if collection_id is not None:
        collection = repository.get_collection(
            collection_id, _principal_user_id(principal)
        )

        if collection is None:
            return {"items": [], "next_cursor": None, "total": 0}

        if collection.get("scope") != "photos":
            raise HTTPException(
                status_code=422,
                detail="collection scope must be photos",
            )

    # Группа верхней панели сужает выборку до адресов своей закладки. Это
    # ОБЛАСТЬ фильтра (AND), а не выбранное значение: если положить её в общий
    # OR, любой бренд или тег при активной подборке возвращал всю подборку —
    # поиск по тегу «не работал». Выбранные в панели адреса остаются фильтром
    # внутри группы; выбор вне группы даёт пустой грид, а не «всё подряд».
    group_addresses = None

    if group:
        group_values = {
            f"addr:{value}" for value in directory_mod.address_ids_for_tab(group)
        }

        if address:
            # Служебные корзины («Требуют проверки», «Нераспознанные» и их
            # подкорзины) не адреса группы: их нельзя выбрасывать, иначе
            # фильтр исчезает и грид показывает всё подряд.
            address = [
                str(value).strip()
                for value in address
                if str(value).strip() in group_values
                or _service_address_value(value)
            ]

        group_addresses = sorted(group_values) or ["addr:-1"]

    if nl_job_id is not None:
        job = jobs_db.get_job(int(nl_job_id))

        if (
            job is None
            or job.get("job_type") not in {"NL_SEARCH", "MEDIA_SEARCH"}
            or job.get("status") != "DONE"
        ):
            raise HTTPException(
                status_code=404,
                detail="результат ИИ-поиска не найден",
            )

        result_ids = (job.get("result") or {}).get("photo_ids") or []
        ids = [str(value) for value in result_ids]

        if not ids:
            return {"items": [], "next_cursor": None, "total": 0}

    items, next_cursor = repository.list_photos(
        limit=limit,
        cursor=cursor,
        query=q,
        addresses=address,
        clients=client,
        date_from=date_from,
        date_to=date_to,
        date_mode=date_mode,
        collection_id=collection_id,
        ids=ids,
        brand=brand,
        tag=tag,
        category=category,
        # The grid shows a photo only after HYBRID has assigned an address
        # (or after a manual override); videos are a separate list.
        recognized_only=True,
        combine=combine,
        sort=sort,
        order=order,
        group_addresses=group_addresses,
        no_number=no_number,
        no_crop=no_crop,
        no_description=no_description,
    )

    # The grid label («За период N фото») needs the size of the whole filtered
    # set, not just the loaded page. Count once, on the first page: subsequent
    # pages are the same set while the user scrolls.
    #
    # `count=0` — страница без счётчика: сама страница отдаётся за десятые доли
    # секунды (LIMIT по индексу даты), а счёт по корпусу у группы «Видеоэкраны»
    # занимает секунды. Окно запрашивает его отдельно и показывает подпись,
    # когда число придёт (аудит 28.10.2026).
    total = None

    if cursor is None and count:
        # Счётчик дорогой (полный проход по корпусу, 1-5 с) и зависит только от
        # фильтра: период, группа, адреса, клиенты. Возврат к прежнему периоду
        # или кнопке берёт готовое число (аудит 28.10.2026).
        total = cache.cached(
            (
                "photos-count",
                q,
                tuple(address or []),
                tuple(client or []),
                brand,
                tag,
                category,
                # Здесь уже ISO-строки: даты нормализованы _date_params выше.
                date_from,
                date_to,
                date_mode,
                combine,
                collection_id,
                tuple(ids or []) if nl_job_id is None else (),
                nl_job_id,
                group,
                no_number,
                no_crop,
                no_description,
            ),
            lambda: repository.count_photos(
                query=q,
                addresses=address,
                clients=client,
                date_from=date_from,
                date_to=date_to,
                date_mode=date_mode,
                collection_id=collection_id,
                ids=ids,
                brand=brand,
                tag=tag,
                category=category,
                recognized_only=True,
                combine=combine,
                group_addresses=group_addresses,
                no_number=no_number,
                no_crop=no_crop,
                no_description=no_description,
            ),
        )

    return {
        "items": [item.model_dump() for item in items],
        "next_cursor": next_cursor,
        "total": total,
    }


@read_router.get("/v1/stats", response_model=None)
def get_stats(
    date_from: date_type | None = Query(None),
    date_to: date_type | None = Query(None),
    date_mode: str = Query("upload", pattern="^(upload|capture)$"),
):
    """Counts for the status bar: totals, period counts, addresses, clients."""

    start, end = _date_params(date_from, date_to)

    # Подвал считается по корпусу (1-2 с) и повторяется при каждом обновлении
    # страницы: короткий кэш по периоду.
    return dict(
        cache.cached(
            ("stats", start, end, date_mode),
            lambda: repository.stats(
                date_from=start,
                date_to=end,
                date_mode=date_mode,
            ),
        )
    )


@read_router.get("/v1/recognition-quality", response_model=None)
def get_recognition_quality():
    """Return the curated, versioned recognition-quality snapshot."""

    from app.api.recognition_quality import load_snapshot

    return load_snapshot()


@read_router.get("/v1/recognition-quality/live", response_model=None)
def get_live_recognition_quality(hybrid_run_id: int | None = Query(None, ge=1)):
    """
    Качество по прогону HYBRID (по умолчанию — последний завершённый).

    Эталон — адрес из имени файла; предсказание — `hybrid_final_id`. Сводка
    по адресам: сколько фото, сколько в слепках, процент совпадений, что
    повлияло на решение и с каким адресом чаще путается.
    """

    from app.api.recognition_quality_live import live_snapshot

    return live_snapshot(hybrid_run_id)


@read_router.get("/v1/recognition-quality/all", response_model=None)
def get_all_recognition_quality(mode: str = Query("current", pattern="^(current|history)$")):
    """
    Качество сортировки за все периоды (вкладка «Качество»).

    В отличие от `/live`, считает по всем фото базы с учётом ручных
    исправлений адреса, нормализации названий и порогов уверенности. В таблице
    — фото в слепке, распознанные фото, совпадение, путаница и рекомендации.
    """

    from app.api.recognition_quality_all import all_snapshot

    return all_snapshot(mode)


@read_router.get("/v1/recognition-quality/runs", response_model=None)
def list_recognition_quality_runs(limit: int = Query(20, ge=1, le=100)):
    """Последние завершённые HYBRID-прогоны (выбор периода в «Качестве»)."""

    from app.api.recognition_quality_live import recent_runs

    return {"items": recent_runs(limit)}


@read_router.get("/v1/system", response_model=None)
def get_system_info():
    return sysinfo.system_info()


@read_router.get("/v1/fingerprints", response_model=None)
def list_fingerprints():
    return {"items": sysinfo.list_fingerprints()}


@read_router.get("/v1/runs/last", response_model=None)
def get_last_run():
    return sysinfo.last_run()


@read_router.get("/v1/runs/activity", response_model=None)
def run_activity():
    """Operation that currently changes recognition state (if any)."""

    from app.runs import coordination

    active = coordination.active_operation()

    return {
        "active": active,
        "message": coordination.busy_message(active) if active else None,
    }


@jobs_router.get(
    "/v1/media-links",
    dependencies=[Depends(require_scope("jobs:read"))],
)
def list_media_links(
    limit: int = Query(100, ge=1, le=200),
    all: bool = Query(False),
    include_unready: bool = Query(False),
    principal=Depends(require_scope("jobs:read")),
):
    """Albion links; by default ready ones, only the caller's own."""

    from app.cloud import albion, repository as cloud_repository

    if all and principal is not None:
        scopes = principal.get("scopes") or set()
        if "*" not in scopes and "users:manage" not in scopes:
            raise HTTPException(
                status_code=403,
                detail="all media links require administrator rights",
            )

    user = principal.get("user") if principal else None
    owner = None if all or user is None else str(user["user_id"])
    return {
        "items": cloud_repository.list_links(
            owner_user_id=owner,
            limit=limit,
            include_unready=include_unready,
        ),
        "configured": albion.is_configured(),
    }


@jobs_router.post(
    "/v1/media-links",
    status_code=202,
    dependencies=[Depends(require_scope("upload:write"))],
)
def create_media_links(
    request: MediaLinkRequest,
    principal=Depends(require_scope("upload:write")),
):
    """Queue one Albion upload per selected photo/video."""

    from app.cloud import albion, repository as cloud_repository

    user = principal.get("user") if principal else None
    # Service tokens may also export; their links carry no personal owner.
    owner_id = str(user["user_id"]) if user else "service"
    owner_name = user.get("name") if user else "service"
    items: list[dict] = []
    job_ids: list[int] = []

    if not albion.is_configured():
        raise HTTPException(
            status_code=503,
            detail="облачное хранилище Albion не настроено",
        )

    for media_kind, ids, pattern in (
        ("photo", request.photo_ids, PHOTO_ID_RE),
        ("video", request.video_ids, re.compile(r"^VI_[0-9a-f]{24}$")),
    ):
        for media_id in ids:
            if not pattern.fullmatch(media_id):
                raise HTTPException(
                    status_code=422,
                    detail=f"invalid {media_kind}_id: {media_id}",
                )
            if cloud_repository.media_source(media_kind, media_id) is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"{media_kind} not found: {media_id}",
                )

            link = cloud_repository.create_pending(
                owner_user_id=owner_id,
                owner_name=owner_name,
                media_kind=media_kind,
                media_id=media_id,
            )
            items.append(link)
            if link["status"] == "READY":
                continue

            try:
                job_id = jobs_db.enqueue(
                    "MEDIA_EXPORT",
                    {"link_id": link["link_id"]},
                )
            except Exception as exc:
                cloud_repository.mark_failed(
                    link["link_id"],
                    f"не удалось поставить загрузку в очередь: {type(exc).__name__}",
                )
                raise HTTPException(
                    status_code=503,
                    detail="не удалось поставить загрузку в очередь",
                ) from exc

            cloud_repository.attach_job(link["link_id"], job_id)
            job_ids.append(job_id)

    return {
        "items": items,
        "job_ids": job_ids,
        "configured": True,
    }


@read_router.get("/v1/runs/history", response_model=None)
def list_run_history(
    kind: str | None = Query(None, pattern=r"^(pipeline|ingest|sort|qwen|scheduler)$"),
    limit: int = Query(20, ge=1, le=200),
):
    """Единая история пользовательских запусков по видам."""

    from app.runs import history

    return {"items": history.list_runs(kind=kind, limit=limit)}


@jobs_router.get(
    "/v1/runs/history/{run_id}/log",
    response_class=Response,
    dependencies=[Depends(require_scope("jobs:read"))],
)
def read_run_log(run_id: int):
    """Безопасно прочитать лог по внутреннему ID; путь/имя файла клиент не задаёт."""

    from app.runs import history

    text = history.read_run_log(run_id)

    if text is None:
        raise HTTPException(status_code=404, detail="run log not found")

    return Response(
        content=text,
        media_type="text/plain; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )


@read_router.get("/v1/data/storage", response_model=None)
def data_storage():
    return data_mod.storage_stats()


@read_router.get("/v1/data/export", response_model=None)
def data_export(format: str = Query("json", pattern=r"^(json|csv)$")):
    """Export photo + QWEN metadata (no absolute paths)."""

    rows = data_mod.export_rows()

    if format == "csv":
        return Response(
            content=data_mod.to_csv(rows),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": "attachment; filename=photos.csv"
            },
        )

    return {"items": rows, "count": len(rows)}


@read_router.get("/v1/addresses", response_model=None)
def list_addresses(
    # `limit` не задаётся: список адресов отдаётся целиком. Молчаливое усечение
    # (1000 строк по алфавиту) прятало адреса от панели, а фильтр по закладке
    # применялся после него — из 95 экранных адресов 34 не доезжали (задание,
    # 28.10.2026). Если ограничение понадобится, оно должно идти после выборки
    # по закладке, а не вместо неё.
    limit: int | None = Query(None, ge=1, le=100000),
    date_from: date_type | None = Query(None),
    date_to: date_type | None = Query(None),
    date_mode: str = Query("upload", pattern="^(upload|capture)$"),
    client: list[str] | None = Query(None, max_length=100),
    group: str | None = Query(
        None, pattern="^(screens|small|rostov|roads|cities|unknown)$"
    ),
    collection_id: list[int] | None = Query(None, max_length=50),
    # Тестовый режим: строка «Нераспознанные» с причинами. Только Администратор.
    include_unresolved: bool = Query(False),
    request: Request = None,
):
    """
    Адреса левой панели, сведённые к сторонам.

    Поверхности одной стороны (A(1), A(2), A(3)) дают одну строку: `ids`
    перечисляет адреса поверхностей, `count`/`period_count` суммируются,
    идентификаторы объединяются. `group` оставляет только адреса выбранной
    группы верхней панели (задание, п. 7) — фильтр идёт в SQL по
    `panel_group`, поэтому список по кнопке полный. `collection_id` (может
    повторяться) грузит список в составе подборок: адресная подборка даёт свои
    адреса, клиентская — адреса, где есть её клиенты (задание, 28.10.2026).
    """

    # `count` is all-time (the panel must not lose it when a period is picked);
    # `period_count` repeats the count inside the caller's date range.
    # `client` narrows the list in client-priority mode.
    start, end = _date_params(date_from, date_to)

    # «Нераспознанные» — тестовый режим администратора. Без права
    # settings:write строка не добавляется, даже если флаг передан.
    if include_unresolved:
        from app.api import auth as auth_mod
        from app.api.config import SESSION_COOKIE

        principal = auth_mod.resolve_principal(
            request.headers.get("authorization") if request else None,
            request.cookies.get(SESSION_COOKIE) if request else None,
        )
        scopes = set((principal or {}).get("scopes") or set())
        include_unresolved = not auth_mod.auth_enabled() or "*" in scopes or "settings:write" in scopes

    # Состав подборок: адреса проверяются по справочнику, клиенты — через
    # фотографии (существующий отбор `clients`), поэтому идут разными путями.
    member_addresses, member_clients = repository.collection_panel_filter(
        collection_id
    )
    clients = _union_values(client, member_clients)

    # Копия списка: запись в кэше переиспользуется между запросами, и случайная
    # правка на месте испортила бы её для всех.
    items = list(cache.cached(
        (
            "addresses",
            limit,
            start,
            end,
            date_mode,
            tuple(clients or []),
            group,
            include_unresolved,
        ),
        lambda: repository.list_addresses(
            limit=limit,
            date_from=start,
            date_to=end,
            date_mode=date_mode,
            clients=clients,
            group=group,
            include_unresolved=include_unresolved,
        ),
    ))

    if member_addresses is not None:
        items = [
            item
            for item in items
            # Служебные строки «Требуют проверки» и «Нераспознанные» — не
            # адреса, их не сужаем.
            if item.get("review")
            or item.get("unresolved")
            or _address_in_values(item, member_addresses)
        ]

    from app.api import sides as sides_mod

    grouped: list[dict] = []
    by_key: dict[tuple[str, str, str], dict] = {}
    order: list[tuple[str, str, str]] = []

    for item in items:
        # «Требуют проверки» и «Нераспознанные» — служебные строки, их не
        # сводим к сторонам.
        if item.get("review") or item.get("unresolved"):
            grouped.append(item)
            continue

        base, side = sides_mod.split_legal_side(item.get("legal_address") or "")
        parent = sides_mod.parent_side(side, item.get("format") or "")
        key = (base.casefold(), str(item.get("format") or "").casefold(), parent)

        entry = by_key.get(key)

        if entry is None:
            entry = {
                "address": item.get("address"),
                "address_id": item.get("address_id"),
                # id всех поверхностей стороны: выбор в панели отмечает их разом.
                "ids": [],
                "name": (
                    item.get("simple_address") or f"{base}, {parent}"
                ).strip(", "),
                "simple_address": item.get("simple_address") or "",
                "legal_address": base,
                "format": item.get("format") or "",
                "city": item.get("city") or "",
                "scope": item.get("scope") or "",
                "side": parent,
                "fingerprints": [],
                "count": 0,
                "period_count": 0,
                "review": False,
            }
            by_key[key] = entry
            order.append(key)

        entry["ids"].append(item.get("address_id"))
        entry["count"] += int(item.get("count") or 0)
        entry["period_count"] += int(item.get("period_count") or 0)

        for fingerprint_id in item.get("fingerprints") or []:
            if fingerprint_id not in entry["fingerprints"]:
                entry["fingerprints"].append(fingerprint_id)

    grouped.extend(by_key[key] for key in order)

    return {"items": grouped}


@read_router.get("/v1/clients", response_model=None)
def list_clients(
    limit: int = Query(100, ge=1, le=500),
    cursor: str | None = Query(None, max_length=500),
    address: list[str] | None = Query(None, max_length=1000),
):
    """
    Клиенты и бренды для правой панели: страница по алфавиту + курсор.

    Панель листает список при прокрутке, поэтому отдаём `next_cursor`: без
    него панель была бы ограничена первыми ста именами (в корпусе их больше
    двухсот), а найти остальные можно было только через строку поиска.

    `address` narrowing is used in address-priority mode.

    Первая страница кэшируется коротко: панель считает клиентов по всему
    корпусу (2-4 с), а список меняется только пайплайном. Страницы продолжения
    (курсор) не кэшируются — их запрашивают один раз при прокрутке.
    """

    def load() -> tuple[list[dict], str | None]:
        return repository.list_clients(
            limit=limit,
            cursor=cursor,
            addresses=address,
        )

    if cursor is None:
        items, next_cursor = cache.cached(
            ("clients", limit, tuple(address or [])),
            load,
        )
        items = list(items)
    else:
        items, next_cursor = load()

    return {"items": items, "next_cursor": next_cursor}


@read_router.get("/v1/search/suggestions", response_model=None)
def search_suggestions(
    q: str = Query("", max_length=100),
    limit: int = Query(8, ge=1, le=20),
    group: str | None = Query(
        None, pattern="^(screens|small|rostov|roads|cities)$"
    ),
):
    """
    Подсказки строки поиска по уже существующим значениям.

    Ищутся теги, клиенты, бренды и категории (подстрока или триграммное
    сходство). Параллельно запрос всегда конвертируется в другую раскладку —
    так «rjvfyjdf» подсказывает «Комарова» сразу, а прямые латинские находки
    (бренды вроде ORION) не блокируются. Опечатки ловит pg_trgm в обоих
    запросах. `group` ограничивает подсказки-адреса активной закладкой;
    сами результаты поиска сужает тот же `group` в `/photos`.
    """

    term = q.strip()

    if len(term) < 2:
        return {"items": [], "layout": None}

    items = repository.suggest_terms(term, limit=limit, group=group)

    # Каноническое имя из справочника алиасов: строка подсказок склеивает
    # написания одного рекламодателя («Союз машиностроителей России» и
    # варианты) в одну строку.
    try:
        aliases = repository.client_alias_map()
    except Exception:  # noqa: BLE001 - подсказки не должны падать из-за словаря
        aliases = {}

    for item in items:
        canonical = aliases.get(str(item.get("value") or "").strip().lower())

        if canonical:
            item["canonical"] = canonical
    layout = None

    # Конвертация раскладки — ПАРАЛЛЕЛЬНО набору, а не только как запасной
    # вариант при малом числе прямых подсказок (владелец, 20.11.2026):
    # латинское «rjvfyjdf» сразу подсказывает теги «Комарова» рядом с
    # прямыми (латинскими) находками. Нечёткий поиск (pg_trgm) покрывает
    # опечатки в обоих запросах.
    converted = to_other_layout(term).strip()

    if converted and converted.lower() != term.lower():
        alt_items = repository.suggest_terms(
            converted, limit=limit, group=group
        )

        if alt_items:
            layout = {"query": converted, "items": alt_items}

    return {"items": items, "layout": layout}


@read_router.get("/v1/search/matches", response_model=None)
def search_matches(
    q: str = Query("", max_length=100),
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    date_mode: str = Query("upload", pattern="^(upload|capture)$"),
    group: str | None = Query(
        None, pattern="^(screens|small|rostov|roads|cities)$"
    ),
):
    """
    Где встречается запрос: имена (клиент, бренд, тег) и адреса фото.

    Нужно панелям грида: список адресов и клиентов остаётся полным, а строки,
    у которых есть фото по текущему поиску, подсвечиваются. Считается по тем
    же условиям, что и выдача (`_photo_where`), поэтому подсветка не
    расходится с гридом.
    """

    term = q.strip()

    if len(term) < 2:
        return {"names": [], "addresses": []}

    return cache.cached(
        ("search-matches", term, date_from, date_to, date_mode, group),
        lambda: repository.search_matches(
            query=term,
            date_from=date_from,
            date_to=date_to,
            date_mode=date_mode,
            group=group,
        ),
    )


@read_router.get("/v1/photos/dates", response_model=None)
def list_photo_dates(
    q: str | None = Query(None, max_length=256),
    address: list[str] | None = Query(None, max_length=1000),
    client: list[str] | None = Query(None, max_length=100),
    brand: str | None = Query(None, max_length=200),
    tag: str | None = Query(None, max_length=200),
    category: str | None = Query(None, max_length=200),
    date_from: date_type | None = Query(None),
    date_to: date_type | None = Query(None),
    date_mode: str = Query("capture", pattern="^(upload|capture)$"),
    collection_id: int | None = Query(None, ge=1),
    group: str | None = Query(
        None, pattern="^(screens|small|rostov|roads|cities)$"
    ),
    principal=Depends(require_scope("read")),
):
    """
    Дни с числом фото — плитки «По датам» мобильного PWA.

    Отдаёт все реально существующие дни съёмки за выбранный период, а не
    только те, что попали в первую страницу `/v1/photos`: грид с лимитом
    100 фото показывал бы один-два дня даже за год. Условия отбора — те же
    (`_photo_where`), что у самого грида.

    Объявлен до `/v1/photos/{photo_id}`: иначе «dates» ушёл бы в параметр
    photo_id и маршрут ответил бы 404.
    """

    date_from, date_to = _date_params(date_from, date_to)

    if collection_id is not None:
        collection = repository.get_collection(
            collection_id, _principal_user_id(principal)
        )

        if collection is None:
            return {"items": [], "total": 0}

        if collection.get("scope") != "photos":
            raise HTTPException(
                status_code=422,
                detail="collection scope must be photos",
            )

    group_addresses = None

    if group:
        group_values = {
            f"addr:{value}" for value in directory_mod.address_ids_for_tab(group)
        }

        if address:
            # Служебные корзины («Требуют проверки», «Нераспознанные» и их
            # подкорзины) не адреса группы: их нельзя выбрасывать, иначе
            # фильтр исчезает и грид показывает всё подряд.
            address = [
                str(value).strip()
                for value in address
                if str(value).strip() in group_values
                or _service_address_value(value)
            ]

        group_addresses = sorted(group_values) or ["addr:-1"]

    items = repository.list_photo_dates(
        query=q,
        addresses=address,
        clients=client,
        date_from=date_from,
        date_to=date_to,
        date_mode=date_mode,
        collection_id=collection_id,
        brand=brand,
        tag=tag,
        category=category,
        recognized_only=True,
        group_addresses=group_addresses,
    )

    return {"items": items, "total": sum(item["photos"] for item in items)}


@read_router.get("/v1/photos/{photo_id}", response_model=None)
def get_photo(photo_id: str):
    photo_id = _validate_photo_id(photo_id)
    photo = repository.get_photo(photo_id)

    if photo is None:
        raise HTTPException(status_code=404, detail="photo not found")

    return photo.model_dump()


@read_router.get("/v1/photos/{photo_id}/details", response_model=None)
def get_photo_details(photo_id: str):
    """Registered photo plus its QWEN metadata (brand/category/objects/...)."""

    photo_id = _validate_photo_id(photo_id)
    photo = repository.get_photo(photo_id)

    if photo is None:
        raise HTTPException(status_code=404, detail="photo not found")

    qwen_meta = qwen_db.get(photo_id)

    if qwen_meta is not None and qwen_meta.get("error_message"):
        # Keep the message but drop any absolute local path in it.
        source = repository.get_photo_source(photo_id)
        qwen_meta["error_message"] = redact_paths(
            qwen_meta["error_message"],
            source["source_path"] if source else None,
        )

    return {
        "photo": photo.model_dump(),
        "qwen": qwen_meta,
        "address_override": repository.get_photo_address_override(photo_id),
    }


@read_router.get("/v1/photos/{photo_id}/trace", response_model=None)
def get_photo_trace(photo_id: str):
    """Цепочка распознавания фото: табличка → DINO → HYBRID → арбитраж."""

    photo_id = _validate_photo_id(photo_id)
    trace = repository.photo_trace(photo_id)

    if trace is None:
        raise HTTPException(status_code=404, detail="photo not found")

    return trace


@jobs_router.put(
    "/v1/photos/{photo_id}/qwen-text",
    response_model=None,
    dependencies=[Depends(require_scope("photos:write"))],
)
def update_photo_qwen_text(photo_id: str, request: QwenTextUpdate):
    """Save a hand-edited description from the photo card."""

    photo_id = _validate_photo_id(photo_id)

    if repository.get_photo(photo_id) is None:
        raise HTTPException(status_code=404, detail="photo not found")

    # Ручная правка идёт мимо обработки QWEN, поэтому запрещённые к выдаче
    # слова проверяются здесь: сохранить их молча нельзя (владелец, 21.11.2026).
    from app.qwen import processor as qwen_processor
    from app.qwen.sanitize import forbidden_hits

    payload = {**request.model_dump(), "tags": request.tags}
    hits = forbidden_hits(payload, qwen_processor.forbidden_words())

    if hits:
        labels = {
            "description": "описание",
            "client": "клиент",
            "brand": "бренд",
            "tags": "теги",
        }
        first = hits[0]
        raise HTTPException(
            status_code=422,
            detail=(
                f"Запрещённое к выдаче слово «{first['word']}» "
                f"в поле «{labels.get(first['field'], first['field'])}» — "
                "уберите его и сохраните снова"
            ),
        )

    qwen_db.save_manual(
        photo_id,
        fields=payload,
    )

    return qwen_db.get(photo_id)


@read_router.get("/v1/photos/{photo_id}/qwen-history", response_model=None)
def get_qwen_history(
    photo_id: str,
    limit: int = Query(10, ge=1, le=100),
):
    """
    Прежние результаты распознавания этого фото, новые сверху.

    Успешный ответ перезаписывает поля `photo_qwen` (владелец: «полная
    перезапись + история версий»), поэтому вытесненные результаты лежат здесь —
    их можно сравнить и вернуть.
    """

    photo_id = _validate_photo_id(photo_id)

    return {"items": qwen_db.list_history(photo_id, limit=limit)}


@read_router.get("/v1/qwen/history", response_model=None)
def get_global_qwen_history(limit: int = Query(200, ge=1, le=1000)):
    """Recent QWEN versions across all photos in a plain-text-ready form."""
    items = qwen_db.list_global_history(limit=limit)
    lines = []
    for item in items:
        when = str(item.get("replaced_at") or "").replace("T", " ")[:19] or "—"
        name = item.get("filename") or item.get("photo_id") or "—"
        tags = item.get("tags") or []
        if isinstance(tags, list):
            tags = ", ".join(str(tag) for tag in tags)
        lines.append(
            f"{when} | {name} | модель: {item.get('qwen_model') or '—'}"
            f" → {item.get('replaced_by_model') or '—'} | {item.get('status') or '—'}\n"
            f"клиент: {item.get('client') or '—'}, бренд: {item.get('brand') or '—'}, "
            f"категория: {item.get('category') or '—'}, теги: {tags or '—'}\n"
            f"{item.get('description') or '—'}"
        )
    return {"items": items, "text": "\n\n".join(lines)}


@read_router.get("/v1/photos/{photo_id}/previews/{size}")
def get_preview(photo_id: str, size: str) -> Response:
    photo_id = _validate_photo_id(photo_id)

    if size not in PREVIEW_SIZES:
        raise HTTPException(status_code=404, detail="unknown preview size")

    # Path is built from photo_id, never from a client-supplied path.
    paths = build_preview_paths(
        preview_root=PREVIEW_ROOT,
        photo_id=photo_id,
    )
    requested = paths.small if size == "small" else paths.middle

    # Текущий формат (SCENE_PREVIEW_FORMAT), затем прежний JPEG: во время
    # перехода часть файлов ещё не пересоздана, и отдавать 404 нельзя.
    path = next(
        (candidate for candidate in preview_candidates(requested) if candidate.is_file()),
        None,
    )

    if path is None:
        raise HTTPException(status_code=404, detail="preview not found")

    return Response(
        content=path.read_bytes(),
        media_type=preview_media_type(path),
        headers={"Cache-Control": "public, max-age=3600"},
    )


@read_router.get("/v1/photos/{photo_id}/original/status")
def get_original_status(photo_id: str) -> dict:
    """
    Whether the original file of a photo can be served right now.

    The UI calls this before the user clicks "посмотреть" or "скачать", so a
    disappeared original (unmounted volume, deleted file) turns into
    "оригинал недоступен, используйте превью" instead of a failed request.
    Only the availability is reported — never the path, and nothing is read.
    The photo row itself is never deleted: the preview stays usable.
    """

    photo_id = _validate_photo_id(photo_id)
    source = repository.get_photo_source(photo_id)

    if source is None:
        raise HTTPException(status_code=404, detail="photo not found")

    status = file_access.original_availability(
        source.get("source_path"), ORIGINALS_ROOTS
    )

    return {
        "photo_id": photo_id,
        "available": status == file_access.ORIGINAL_OK,
        "reason": status,
    }


def _repoint_module():
    import importlib.util
    from pathlib import Path as _Path

    script = _Path(__file__).resolve().parents[2] / "scripts" / "repair_missing_originals.py"
    spec = importlib.util.spec_from_file_location("repair_missing_originals", script)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


@jobs_router.post(
    "/v1/originals/repoint",
    status_code=202,
    dependencies=[Depends(require_scope("jobs:write"))],
)
def repoint_originals(payload: dict) -> dict:
    """
    Поставить перевеску source_path/filename заданием (не блокирует API).

    По умолчанию dry-run (apply=false). apply=true — обновляет только source_path
    и filename; photo_id/превью/DINO/HYBRID/QWEN не меняются. Результат/прогресс —
    в job (GET /api/v1/jobs/{id}).
    """
    from pathlib import Path as _Path

    from_folder = str((payload or {}).get("from_folder") or "").strip()
    scope = (payload or {}).get("scope")
    scope = str(scope).strip() or None if scope is not None else None
    do_apply = bool((payload or {}).get("apply"))

    if not from_folder:
        raise HTTPException(status_code=422, detail="from_folder is required")
    folder = _Path(from_folder).expanduser()
    if not folder.is_dir():
        raise HTTPException(status_code=422, detail=f"folder not found: {folder}")

    job_id = jobs_db.enqueue_repoint_originals(
        from_folder=str(folder), scope=scope, apply=do_apply
    )
    return {"job_id": job_id, "applied": do_apply, "from_folder": str(folder)}


@read_router.get("/v1/originals/health")
def get_originals_health() -> dict:
    """
    Сводка по корням оригиналов: подключён ли том и сколько записей на нём.

    Отвечает на вопрос «почему у стольких фото оригинал недоступен» до того, как
    открывать карточки: корень без каталога — это отмонтированный том, а не
    пропавшие файлы. Файлы не перебираются (см. `repository.originals_health`),
    поэтому запрос безопасен для обработчика. Полный пофайловый обход —
    `scripts/check_originals.py`.
    """

    return repository.originals_health()


@read_router.get("/v1/originals/check/latest")
def get_originals_check_latest() -> dict:
    """Последний отчёт полной проверки оригиналов (None — проверок не было)."""

    from app.originals import check as originals_check

    return {"report": originals_check.latest_report()}


@jobs_router.post(
    "/v1/originals/check",
    status_code=202,
    dependencies=[Depends(require_scope("jobs:write"))],
)
def start_originals_check(decode: bool = Query(False)) -> dict:
    """
    Поставить полную проверку оригиналов заданием.

    Обход 57 тыс. файлов идёт в воркере: обработчик ждать его не должен.
    Прогресс — `GET /api/v1/jobs/{id}`, готовый отчёт —
    `GET /api/v1/originals/check/latest`.

    `?decode=true` — дополнительно полностью читать каждый файл и считать
    повреждённые (файл есть, но не декодируется). Такой обход в десятки раз
    дольше, поэтому по умолчанию выключен.
    """

    from app.originals import check as originals_check

    if not ORIGINALS_ROOTS:
        raise HTTPException(
            status_code=503,
            detail="SCENE_ORIGINALS_ROOTS не задан: проверять нечего",
        )

    job_id = jobs_db.enqueue_originals_check(decode=decode)

    return {
        # Если такая проверка уже стоит в очереди или идёт, вернётся её id:
        # кнопка показывает прогресс существующего задания, а не создаёт второе.
        "job_id": job_id,
        "decode": decode,
        "report_dir": str(originals_check.reports_dir()),
    }


def preview_candidates(path: Path) -> list[Path]:
    """Пути превью этого размера: текущий формат, затем прежний JPEG."""

    return preview_formats.candidate_paths(path)


def preview_media_type(path: Path) -> str:
    """MIME по расширению отданного файла, а не по настройке."""

    suffix = path.suffix.lower()

    for _name, (extension, media) in preview_formats.FORMATS.items():
        if suffix == extension:
            return media

    return preview_formats.media_type()


def _allowed_original_path(source_path: str) -> Path | None:
    """Shared fail-closed check used by photo archive/download routes."""

    return file_access.allowed_media_path(source_path, ORIGINALS_ROOTS)


@originals_router.get(
    "/v1/photos/{photo_id}/original",
    dependencies=[Depends(require_scope("originals"))],
)
def get_original(photo_id: str) -> Response:
    photo_id = _validate_photo_id(photo_id)

    # Path comes from the database registration, never from the client.
    if not ORIGINALS_ROOTS:
        raise HTTPException(
            status_code=503,
            detail="originals are not configured (SCENE_ORIGINALS_ROOTS)",
        )

    source = repository.get_photo_source(photo_id)

    if source is None:
        raise HTTPException(status_code=404, detail="photo not found")

    resolved = _allowed_original_path(source["source_path"])

    if resolved is None:
        # 404 (not 403) so we do not confirm a file exists outside the volume.
        raise HTTPException(status_code=404, detail="original not found")

    # Stream from disk (chunked, supports single byte-ranges) instead of
    # reading the whole original into memory: large photos and several
    # concurrent downloads must not spike the API process RSS.
    return FileResponse(
        resolved,
        media_type="image/jpeg",
        headers={"Cache-Control": "private, max-age=300"},
    )


@originals_router.post(
    "/v1/photos/archive",
    dependencies=[Depends(require_scope("originals"))],
)
def download_archive(request: ArchiveRequest):
    """
    ZIP of the selected photos, assembled on the server.

    The window sends, for each photo, the name it would use when downloading it
    alone (original name or "<address>__<name>"); names are sanitised here so an
    entry can never escape the extraction folder. Files themselves are read from
    the registered source paths inside the allowed roots, as for a single
    download - nothing comes from the request but the ids and the labels.
    """

    if not request.items:
        raise HTTPException(status_code=400, detail="выбор пуст")

    if len(request.items) > archive_mod.MAX_ITEMS:
        raise HTTPException(
            status_code=413,
            detail=f"в одном архиве не больше {archive_mod.MAX_ITEMS} файлов",
        )

    if not ORIGINALS_ROOTS:
        raise HTTPException(
            status_code=503,
            detail="originals are not configured (SCENE_ORIGINALS_ROOTS)",
        )

    wanted: list[str] = []

    for item in request.items:
        try:
            wanted.append(_validate_photo_id(item.photo_id))
        except HTTPException:
            # A malformed id never comes from the window; skip it instead of
            # failing the whole archive.
            continue

    if not wanted:
        raise HTTPException(status_code=404, detail="подходящих файлов не найдено")

    sources = repository.photo_sources(wanted)

    entries: list[tuple[Path, str]] = []

    for item in request.items:
        source = sources.get(item.photo_id)

        if source is None:
            continue

        path = _allowed_original_path(source["source_path"])

        if path is None:
            continue

        name = archive_mod.safe_archive_name(
            item.name,
            source.get("filename") or f"{item.photo_id}.jpg",
        )

        entries.append((path, name))

    if not entries:
        raise HTTPException(status_code=404, detail="подходящих файлов не найдено")

    try:
        buffer, _total = archive_mod.build_archive(entries)
    except archive_mod.ArchiveError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc

    return StreamingResponse(
        buffer,
        media_type="application/zip",
        headers={
            "Content-Disposition": 'attachment; filename="photobase.zip"',
            # Built per request, possibly large: never cached.
            "Cache-Control": "no-store",
        },
    )


@read_router.get(
    "/v1/sort/status",
    response_model=None,
    dependencies=[Depends(require_scope("jobs:read"))],
)
def get_sort_status():
    """Последняя сортировка: совпадения, статус, режимы и текущий batch."""

    from app.runs import sort_status as sort_status_mod

    return sort_status_mod.status()


@read_router.get("/v1/batches/dino", response_model=None)
def list_dino_batches(
    limit: int = Query(50, ge=1, le=100),
    cursor: int | None = Query(None, ge=1),
):
    items, next_cursor = repository.list_dino_batches(
        limit=limit,
        cursor=cursor,
    )
    return {
        "items": [item.model_dump() for item in items],
        "next_cursor": next_cursor,
    }


@read_router.get("/v1/batches/dino/{batch_id}", response_model=None)
def get_dino_batch(batch_id: int):
    batch = repository.get_dino_batch(batch_id)

    if batch is None:
        raise HTTPException(status_code=404, detail="batch not found")

    return batch.model_dump()


@read_router.get("/v1/batches/dino/{batch_id}/runs", response_model=None)
def list_dino_runs(
    batch_id: int,
    limit: int = Query(50, ge=1, le=100),
    cursor: int | None = Query(None, ge=1),
):
    if repository.get_dino_batch(batch_id) is None:
        raise HTTPException(status_code=404, detail="batch not found")

    items, next_cursor = repository.list_dino_runs(
        batch_id=batch_id,
        limit=limit,
        cursor=cursor,
    )
    return {
        "items": [item.model_dump() for item in items],
        "next_cursor": next_cursor,
    }


@read_router.get("/v1/hybrid/runs", response_model=None)
def list_hybrid_runs(
    limit: int = Query(50, ge=1, le=100),
    cursor: int | None = Query(None, ge=1),
):
    items, next_cursor = repository.list_hybrid_runs(
        limit=limit,
        cursor=cursor,
    )
    return {
        "items": [item.model_dump() for item in items],
        "next_cursor": next_cursor,
    }


# ---------------------------------------------------------------------------
# Job queue: create a batch/run and enqueue deferred processing.
# Inference runs in app.jobs.worker, never here.
# ---------------------------------------------------------------------------


@jobs_router.post(
    "/v1/jobs/dino-batch",
    status_code=202,
    dependencies=[Depends(require_scope("jobs:write"))],
)
def enqueue_dino_batch(request: DinoBatchRequest):
    if (
        request.run_type == "FORCE_RERUN"
        and not request.photo_ids
        and not (request.date_from or request.date_to)
    ):
        raise HTTPException(
            status_code=422,
            detail="FORCE_RERUN requires photo_ids or a date period",
        )

    from app.runs import coordination

    try:
        with coordination.launch_guard():
            active = coordination.active_operation()

            if active:
                raise HTTPException(
                    status_code=409,
                    detail=coordination.busy_message(active),
                )

            return _enqueue_dino_batch_impl(request)
    except coordination.OperationBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _archive_sort_state_before_reset() -> dict:
    """
    Сохранить текущее DONE-состояние DINO/HYBRID в архивные таблицы.

    Сброс сортировки помечает рабочие строки SUPERSEDED — история остаётся
    в рабочих таблицах, но понятного снимка «как было до пересчёта» нет.
    Архив (schema/049) даёт такой снимок: DONE-прогоны с кандидатами,
    DONE-вердикты гибрида и метаданные батчей/прогонов. Повторный сброс
    уже заархивированное не дублирует (дедуп по натуральным ключам).
    """

    from app.ingest.database import get_connection

    statements = (
        (
            "dino_batches",
            """
            INSERT INTO public.dino_batches_archive (
                batch_id, run_type, status, total_count, completed_count,
                failed_count, created_at, started_at, finished_at
            )
            SELECT batch_id, run_type, status, total_count, completed_count,
                   failed_count, created_at, started_at, finished_at
            FROM public.dino_batches AS b
            WHERE NOT EXISTS (
                SELECT 1 FROM public.dino_batches_archive AS a
                WHERE a.batch_id = b.batch_id
            )
            """,
        ),
        (
            "dino_runs",
            """
            INSERT INTO public.dino_runs_archive (
                run_id, photo_id, run_type, status, dino_best_id, dino_score,
                dino_second_score, dino_margin, dino_confidence, dino_status,
                started_at, finished_at, dino_time_sec, error_message,
                created_at, batch_id
            )
            SELECT run_id, photo_id, run_type, status, dino_best_id, dino_score,
                   dino_second_score, dino_margin, dino_confidence, dino_status,
                   started_at, finished_at, dino_time_sec, error_message,
                   created_at, batch_id
            FROM public.dino_runs AS r
            WHERE r.status = 'DONE'
              AND NOT EXISTS (
                  SELECT 1 FROM public.dino_runs_archive AS a
                  WHERE a.run_id = r.run_id
              )
            """,
        ),
        (
            "dino_candidates",
            """
            INSERT INTO public.dino_candidates_archive (
                run_id, rank, fingerprint_id, score, global_score,
                environment_score, color_score, spatial_score, best_image,
                best_image_score
            )
            SELECT run_id, rank, fingerprint_id, score, global_score,
                   environment_score, color_score, spatial_score, best_image,
                   best_image_score
            FROM public.dino_candidates AS c
            WHERE c.run_id IN (
                      SELECT run_id FROM public.dino_runs WHERE status = 'DONE'
                  )
              AND NOT EXISTS (
                  SELECT 1 FROM public.dino_candidates_archive AS a
                  WHERE a.run_id = c.run_id AND a.rank = c.rank
                    AND a.fingerprint_id IS NOT DISTINCT FROM c.fingerprint_id
              )
            """,
        ),
        (
            "hybrid_runs",
            """
            INSERT INTO public.hybrid_runs_archive (
                hybrid_run_id, dino_batch_id, status, total_count,
                completed_count, failed_count, created_at, started_at,
                finished_at
            )
            SELECT hybrid_run_id, dino_batch_id, status, total_count,
                   completed_count, failed_count, created_at, started_at,
                   finished_at
            FROM public.hybrid_runs AS h
            WHERE NOT EXISTS (
                SELECT 1 FROM public.hybrid_runs_archive AS a
                WHERE a.hybrid_run_id = h.hybrid_run_id
            )
            """,
        ),
        (
            "hybrid_results",
            """
            INSERT INTO public.hybrid_results_archive (
                hybrid_run_id, photo_id, dino_run_id, hybrid_original_id,
                hybrid_final_id, hybrid_changed, hybrid_old_score,
                hybrid_score, hybrid_margin, hybrid_neighbors, status,
                error_message, hybrid_time_sec, created_at, finished_at
            )
            SELECT hybrid_run_id, photo_id, dino_run_id, hybrid_original_id,
                   hybrid_final_id, hybrid_changed, hybrid_old_score,
                   hybrid_score, hybrid_margin, hybrid_neighbors, status,
                   error_message, hybrid_time_sec, created_at, finished_at
            FROM public.hybrid_results AS r
            WHERE r.status = 'DONE'
              AND NOT EXISTS (
                  SELECT 1 FROM public.hybrid_results_archive AS a
                  WHERE a.hybrid_run_id = r.hybrid_run_id
                    AND a.photo_id = r.photo_id
              )
            """,
        ),
    )

    archived: dict[str, int] = {}

    with get_connection() as conn:
        with conn.cursor() as cur:
            for name, sql in statements:
                cur.execute(sql)
                archived[name] = max(0, int(cur.rowcount or 0))

    return archived


@jobs_router.post(
    "/v1/sort/reset",
    status_code=202,
    dependencies=[Depends(require_scope("jobs:write"))],
)
def reset_sorting():
    """
    Recalculate DINO/HYBRID for every photo against the current fingerprints.

    NORMAL only picks photos without a successful DINO run, so a newly added
    fingerprint never affects photos that were sorted before it. This endpoint
    creates an explicit FORCE_RERUN batch over all registered photos. Existing
    runs are kept; new rows become the latest verdict.
    """

    from app.runs import coordination

    try:
        with coordination.launch_guard():
            active = coordination.active_operation()

            if active:
                raise HTTPException(
                    status_code=409,
                    detail=coordination.busy_message(active),
                )

            photo_ids = repository.all_photo_ids()

            if not photo_ids:
                raise HTTPException(status_code=422, detail="no photos to sort")

            # Сначала снимок текущего состояния в архив, потом обнуление:
            # откатить пересмотр можно сверкой с *_archive.
            result_archived = _archive_sort_state_before_reset()

            result = _enqueue_dino_batch_impl(
                DinoBatchRequest(
                    run_type="FORCE_RERUN",
                    photo_ids=photo_ids,
                    mode="outofqueue",
                    auto_hybrid=True,
                )
            )
            # Адреса и текущие вердикты очищаются сразу: пока идёт новый
            # пересчёт, колонка адреса пустая, затем заполняется заново.
            # Строки не удаляются — они остаются историей со статусом
            # SUPERSEDED.
            result["superseded_hybrid_results"] = hybrid_db.supersede_done_results()
            # DINO — запасной источник адреса, пока нет вердикта HYBRID.
            # Помечаем и его, иначе адрес сразу вернётся из старого DINO.
            result["superseded_dino_runs"] = dino_db.supersede_done_runs(
                exclude_batch_id=int(result.get("batch_id") or 0) or None
            )
            from app.runs import sort_resume

            sort_resume.clear()
            result["archived"] = result_archived
            return result
    except coordination.OperationBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@jobs_router.post(
    "/v1/sort/stop",
    status_code=202,
    dependencies=[Depends(require_scope("jobs:write"))],
)
def stop_sorting():
    """Stop the running manual sort and remember where it stopped."""

    from app.runs import coordination, sort_resume

    active = coordination.active_operation()

    if not active or active.get("kind") != "sort":
        raise HTTPException(status_code=409, detail="сортировка сейчас не идёт")

    job = jobs_db.get_job(int(active["job_id"]))
    if job is None:
        raise HTTPException(status_code=404, detail="job not found")

    payload = job.get("payload") or {}
    job_type = job.get("job_type")

    if job_type == "HYBRID_RUN":
        hybrid_run = hybrid_db.get_run(int(payload["hybrid_run_id"]))
        batch_id = int(hybrid_run.dino_batch_id)
        stage = "HYBRID"
    else:
        batch_id = int(payload["batch_id"])
        stage = "DINO"

    if not jobs_db.mark_cancelled(int(job["id"])):
        raise HTTPException(status_code=409, detail="job is already finished")

    saved = sort_resume.save(batch_id, stage)
    return {"stopped": True, **saved}


@jobs_router.post(
    "/v1/sort/continue",
    status_code=202,
    dependencies=[Depends(require_scope("jobs:write"))],
)
def continue_sorting():
    """Continue a stopped sort: only unfinished photos, then HYBRID."""

    from app.ingest.database import get_connection
    from app.runs import coordination, sort_resume

    state = sort_resume.load()
    if state is None:
        raise HTTPException(status_code=409, detail="нет остановленной сортировки")

    try:
        with coordination.launch_guard():
            active = coordination.active_operation()
            if active:
                raise HTTPException(
                    status_code=409,
                    detail=coordination.busy_message(active),
                )

            batch_id = int(state["batch_id"])

            if state["stage"] == "DINO":
                with get_connection() as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT photo_id, status FROM public.dino_runs "
                            "WHERE batch_id = %s",
                            (batch_id,),
                        )
                        rows = cur.fetchall()

                all_ids = {str(row[0]) for row in rows}
                done_ids = {str(row[0]) for row in rows if row[1] == "DONE"}
                missing = sorted(all_ids - done_ids)

                if missing:
                    sort_resume.clear()
                    return _enqueue_dino_batch_impl(
                        DinoBatchRequest(
                            run_type="FORCE_RERUN",
                            photo_ids=missing,
                            mode="outofqueue",
                            auto_hybrid=True,
                        )
                    )

            hybrid, job_id, _history_id = hybrid_db.create_and_enqueue_run(batch_id)
            sort_resume.clear()
            return {
                "job_id": job_id,
                "hybrid_run_id": hybrid.hybrid_run_id,
                "status": hybrid.status,
                "total_count": hybrid.total_count,
            }
    except coordination.OperationBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _enqueue_dino_batch_impl(request: DinoBatchRequest):
    if (
        request.run_type == "FORCE_RERUN"
        and not request.photo_ids
        and not (request.date_from or request.date_to)
    ):
        raise HTTPException(
            status_code=422,
            detail="FORCE_RERUN requires photo_ids or a date period",
        )

    date_from, date_to = _date_params(request.date_from, request.date_to)

    try:
        batch = dino_db.create_batch(
            request.run_type,
            request.photo_ids,
            date_from=date_from,
            date_to=date_to,
            date_mode=request.date_mode,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    from app.runs import history as run_history

    try:
        history_id = run_history.create_run(
            kind="sort",
            mode=request.mode or "manual",
            title=f"DINO batch #{batch.batch_id}",
            total=batch.total_count,
            counts=run_history.initial_sort_counts(
                batch.total_count,
                dino=True,
                hybrid=bool(request.auto_hybrid),
            ),
            source_id=batch.batch_id,
            status="RUNNING" if batch.total_count else "PENDING",
            started=True,
        )
    except Exception:
        history_id = None
    job_id = None

    if batch.total_count > 0:
        try:
            job_id = jobs_db.enqueue(
                "DINO_BATCH",
                {
                    "batch_id": batch.batch_id,
                    "auto_hybrid": bool(request.auto_hybrid),
                },
                run_history_id=history_id,
            )
        except Exception as exc:
            if history_id is not None:
                try:
                    run_history.update_run(
                        history_id,
                        status="FAILED",
                        message=f"Не удалось поставить DINO batch в очередь: {type(exc).__name__}",
                        finished=True,
                        error_count_delta=1,
                        log_lines=[f"enqueue failed: {type(exc).__name__}"],
                    )
                except Exception:
                    pass
            raise

        _finish_sort_history_enqueue(run_history, history_id, [job_id], batch.total_count)
    else:
        _finish_sort_history_enqueue(run_history, history_id, [], 0)

    return {
        "job_id": job_id,
        "batch_id": batch.batch_id,
        "batch_status": batch.status,
        "total_count": batch.total_count,
    }


def _finish_sort_history_enqueue(history_module, run_id, job_ids, total):
    if run_id is None:
        return
    try:
        history_module.add_jobs(run_id, job_ids)
        # One DINO/HYBRID queue job covers the whole batch: all photos are
        # tracked, none are "untracked".
        history_module.finish_enqueue(run_id, total=total, covered=total)
    except Exception:
        # History is observational; already-created jobs remain authoritative.
        return


@jobs_router.post(
    "/v1/jobs/hybrid",
    status_code=202,
    dependencies=[Depends(require_scope("jobs:write"))],
)
def enqueue_hybrid(request: HybridRequest):
    from app.runs import coordination

    try:
        with coordination.launch_guard():
            active = coordination.active_operation()

            if active:
                raise HTTPException(
                    status_code=409,
                    detail=coordination.busy_message(active),
                )

            return _enqueue_hybrid_impl(request)
    except coordination.OperationBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _enqueue_hybrid_impl(request: HybridRequest):
    try:
        run, job_id, _history_id = hybrid_db.create_and_enqueue_run(
            request.dino_batch_id,
            history_spec={
                "mode": "manual",
                "title_prefix": "HYBRID run",
            },
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    return {
        "job_id": job_id,
        "hybrid_run_id": run.hybrid_run_id,
        "status": run.status,
        "total_count": run.total_count,
    }


@jobs_router.post(
    "/v1/jobs/qwen",
    status_code=202,
    dependencies=[Depends(require_scope("jobs:write"))],
)
def enqueue_qwen(request: QwenJobRequest):
    if request.only_failed:
        photo_ids = repository.photo_ids_with_qwen_status("FAILED")
    elif request.only_missing:
        # «Дописать отсутствующие»: уже описанные фото в очередь не
        # попадают — их описания остаются как есть.
        photo_ids = repository.photo_ids_without_description()
    elif request.photo_ids is not None:
        # Explicit list (even an empty one) never falls back to the whole
        # corpus: «Пересканировать» в карточке запускает только это фото.
        photo_ids = request.photo_ids
    else:
        photo_ids = repository.all_photo_ids()

    if request.photo_ids:
        invalid = [
            value
            for value in request.photo_ids
            if not PHOTO_ID_RE.fullmatch(value)
        ]

        if invalid:
            raise HTTPException(
                status_code=422,
                detail=(
                    "invalid photo_id(s): "
                    + ", ".join(invalid[:5])
                ),
            )

    if not photo_ids:
        raise HTTPException(
            status_code=422,
            detail="no photos to process",
        )

    from app.runs import history as run_history

    history_id = run_history.create_run(
        kind="qwen",
        mode="manual",
        title="QWEN: ручной запуск",
        total=len(photo_ids),
    )
    job_ids = []
    skipped = 0

    try:
        for photo_id in photo_ids:
            # Deduplicated: a photo with an active QWEN job is skipped.
            job_id = jobs_db.enqueue_qwen(
                photo_id,
                source="manual",
                provider=request.provider,
                model=request.model,
                run_history_id=history_id,
                # «Пересканировать» в карточке — одно фото: не ждём массовый
                # прогон, который может стоять в очереди часами.
                priority=bool(request.photo_ids and len(request.photo_ids) == 1),
                full_frame=request.full_frame,
            )

            if job_id is None:
                skipped += 1
            else:
                job_ids.append(job_id)
    except Exception as exc:
        run_history.add_jobs(history_id, job_ids, skipped=skipped)
        run_history.finish_enqueue(history_id, total=len(photo_ids), skipped=0)
        run_history.update_run(
            history_id,
            status="PARTIAL" if job_ids else "FAILED",
            message=f"Не удалось полностью поставить задания: {type(exc).__name__}",
            finished=True,
            error_count_delta=1,
            log_lines=[f"enqueue failed: {type(exc).__name__}"],
        )
        raise

    run_history.add_jobs(history_id, job_ids, skipped=skipped)
    run_history.finish_enqueue(history_id, total=len(photo_ids), skipped=0)

    return {
        "jobs": len(job_ids),
        "skipped": skipped,
        "first_job_id": job_ids[0] if job_ids else None,
        "run_history_id": history_id,
    }


@read_router.post("/v1/jobs/qwen/rescan/preview", response_model=None)
def preview_qwen_rescan(request: QwenPeriodPreviewRequest):
    """Read-only impact preview; does not clear rows or enqueue jobs."""

    from app.refine import config as refine_config

    result = repository.qwen_period_preview(
        date_from=request.date_from,
        date_to=request.date_to,
    )
    result["date_mode"] = request.date_mode
    result["provider_model"] = qwen.public_settings()
    result["refine_enabled"] = refine_config.enabled()
    result["rescan_is_destructive_for_period"] = True
    result["history_is_preserved"] = True
    result["queued_job_count_estimate"] = result["photos_in_period"]
    return result


@jobs_router.post(
    "/v1/jobs/qwen/rescan",
    status_code=202,
    dependencies=[Depends(require_scope("jobs:write"))],
)
def rescan_qwen_period(request: QwenRescanRequest):
    """
    Destructive QWEN refresh for one date range.

    Current QWEN rows of the selected photos are copied to
    photo_qwen_history and removed before new QWEN jobs are enqueued.
    """
    # Блокирует только работающая модель. Задания, ждущие в очереди, — не
    # повод отказывать: они обработаются, когда запустится воркер, а повторная
    # постановка по тем же фото дедуплицируется. Раньше ожидание в очереди
    # считалось «активным описанием», и после остановки процесса нельзя было
    # поставить новый период, пока очередь не опустеет (29.10.2026).
    if jobs_db.running_count("QWEN_PHOTO"):
        raise HTTPException(
            status_code=409,
            detail="Сейчас описание QWEN выполняется — дождитесь или остановите его",
        )

    photo_ids = qwen_db.photo_ids_in_period(
        date_from=request.date_from,
        date_to=request.date_to,
        date_mode=request.date_mode,
        address_ids=request.address_ids,
    )
    if not photo_ids:
        raise HTTPException(
            status_code=422,
            detail="За выбранный период и адреса фотографии не найдены",
        )

    config = qwen.resolve_settings()
    if not config.get("provider") or not config.get("model"):
        raise HTTPException(status_code=422, detail="Модель QWEN не настроена")

    from app.runs import history as run_history

    title = f"QWEN: пересканирование {request.date_from} — {request.date_to}"
    history_id = run_history.create_run(
        kind="qwen",
        mode="manual",
        title=title,
        total=len(photo_ids),
    )

    try:
        archived = qwen_db.archive_and_clear(
            photo_ids, replaced_by_model=str(config["model"])
        )
    except Exception as exc:
        run_history.update_run(
            history_id,
            status="FAILED",
            message=f"Архивирование QWEN не выполнено: {type(exc).__name__}",
            finished=True,
            error_count_delta=1,
        )
        raise

    job_ids = []
    skipped = 0
    try:
        for photo_id in photo_ids:
            job_id = jobs_db.enqueue_qwen(
                photo_id,
                source="manual",
                provider=config["provider"],
                model=config["model"],
                run_history_id=history_id,
                skip_refine=True,
            )
            if job_id is None:
                skipped += 1
            else:
                job_ids.append(job_id)
    except Exception as exc:
        run_history.add_jobs(history_id, job_ids, skipped=skipped)
        run_history.finish_enqueue(history_id, total=len(photo_ids), skipped=0)
        run_history.update_run(
            history_id,
            status="PARTIAL" if job_ids else "FAILED",
            message=f"Очистка выполнена, но очередь QWEN не создана полностью: {type(exc).__name__}",
            finished=True,
            error_count_delta=1,
        )
        raise

    run_history.add_jobs(history_id, job_ids, skipped=skipped)
    run_history.finish_enqueue(history_id, total=len(photo_ids), skipped=0)

    return {
        "job_id": job_ids[0] if job_ids else None,
        "jobs": len(job_ids),
        "skipped": skipped,
        "photos": len(photo_ids),
        "archived": archived,
        "model": config["model"],
        "run_history_id": history_id,
    }


@jobs_router.post(
    "/v1/jobs/qwen/scan",
    status_code=202,
    dependencies=[Depends(require_scope("jobs:write"))],
)
def scan_qwen_period(request: QwenPeriodScanRequest):
    """
    Non-destructive QWEN catch-up for one date range.

    Only photos without a successful description are enqueued; existing rows
    are never removed. This is the second half of "skip QWEN in the pipeline,
    run it later for the period".
    """

    config = qwen.resolve_settings()

    if not config.get("provider") or not config.get("model"):
        raise HTTPException(status_code=422, detail="Модель QWEN не настроена")

    photo_ids = qwen_db.photo_ids_missing_in_period(
        date_from=request.date_from,
        date_to=request.date_to,
        date_mode=request.date_mode,
        limit=request.limit,
        address_ids=request.address_ids,
    )

    if not photo_ids:
        return {
            "photos": 0,
            "jobs": 0,
            "skipped": 0,
            "run_history_id": None,
            "model": config["model"],
        }

    from app.runs import history as run_history

    history_id = run_history.create_run(
        kind="qwen",
        mode="manual",
        title=(
            f"QWEN: дозаполнение {request.date_from} — {request.date_to}"
        ),
        total=len(photo_ids),
    )

    job_ids = []
    skipped = 0

    try:
        for photo_id in photo_ids:
            job_id = jobs_db.enqueue_qwen(
                photo_id,
                source="manual",
                provider=config["provider"],
                model=config["model"],
                run_history_id=history_id,
            )

            if job_id is None:
                skipped += 1
            else:
                job_ids.append(job_id)
    except Exception as exc:
        run_history.add_jobs(history_id, job_ids, skipped=skipped)
        run_history.finish_enqueue(history_id, total=len(photo_ids), skipped=0)
        run_history.update_run(
            history_id,
            status="PARTIAL" if job_ids else "FAILED",
            message=f"Очередь QWEN создана не полностью: {type(exc).__name__}",
            finished=True,
            error_count_delta=1,
        )
        raise

    run_history.add_jobs(history_id, job_ids, skipped=skipped)
    run_history.finish_enqueue(history_id, total=len(photo_ids), skipped=0)

    return {
        "photos": len(photo_ids),
        "jobs": len(job_ids),
        "skipped": skipped,
        "run_history_id": history_id,
        "model": config["model"],
    }


@jobs_router.post(
    "/v1/jobs/qwen/stop",
    dependencies=[Depends(require_scope("jobs:write"))],
)
def stop_qwen_jobs():
    """
    Остановить распознавание: активные задания QWEN уходят в CANCELLED.

    Текущий запрос к модели доиграет, но результат не публикуется. Уже
    сделанные описания остаются на месте.
    """

    return {"cancelled": jobs_db.cancel_jobs("QWEN_PHOTO")}


@jobs_router.post(
    "/v1/jobs/qwen/clear",
    dependencies=[Depends(require_scope("jobs:write"))],
)
def clear_qwen_jobs():
    """
    Очистить список заданий QWEN: убрать завершённые (DONE/FAILED/CANCELLED).

    Описания живут в `photo_qwen`, поэтому удаляются только строки журнала
    очереди. Активные задания не тронем.
    """

    return {"deleted": jobs_db.clear_finished_jobs("QWEN_PHOTO")}


@jobs_router.post(
    "/v1/jobs/qwen/pause",
    dependencies=[Depends(require_scope("jobs:write"))],
)
def pause_qwen_jobs():
    """
    Пауза описания: ждущие задания уходят в PAUSED.

    Текущее задание доигрывает — модель не бросают на середине, иначе
    результат пропал бы. Воркер берёт только PENDING, поэтому после паузы
    очередь останавливается между фото.
    """

    paused = jobs_db.pause_jobs("QWEN_PHOTO")

    try:
        from app import settings_store

        settings_store.set_value(
            "qwen_paused_at", datetime.now(timezone.utc).isoformat()
        )
    except Exception:  # noqa: BLE001 - время паузы не должно ломать паузу
        pass

    return {"paused": paused}


@jobs_router.post(
    "/v1/jobs/qwen/resume",
    dependencies=[Depends(require_scope("jobs:write"))],
)
def resume_qwen_jobs():
    """Продолжить описание: приостановленные задания возвращаются в очередь."""

    resumed = jobs_db.resume_jobs("QWEN_PHOTO")

    try:
        from app import settings_store

        settings_store.set_value("qwen_paused_at", None)
    except Exception:  # noqa: BLE001
        pass

    return {"resumed": resumed}


@jobs_router.post(
    "/v1/jobs/ocr-number/stop",
    dependencies=[Depends(require_scope("jobs:write"))],
)
def stop_ocr_number_jobs():
    """
    Остановить OCR-номера: активные задания OCR_NUMBER уходят в CANCELLED.

    Текущий запрос к модели доиграет, но результат не публикуется. Уже сделанные
    номера остаются на месте (повторный прогон с ``scan_only_new`` не трогает
    прочитанные таблички).
    """

    return {"cancelled": jobs_db.cancel_jobs("OCR_NUMBER")}


@jobs_router.post(
    "/v1/jobs/ocr-number/pause",
    dependencies=[Depends(require_scope("jobs:write"))],
)
def pause_ocr_number_jobs():
    """
    Пауза OCR-номера: ждущие задания уходят в PAUSED, текущее фото доигрывает.

    Очередь OCR_NUMBER перестаёт брать новые фото после паузы.
    """

    return {"paused": jobs_db.pause_jobs("OCR_NUMBER")}


@jobs_router.post(
    "/v1/jobs/ocr-number/resume",
    dependencies=[Depends(require_scope("jobs:write"))],
)
def resume_ocr_number_jobs(run_id: int | None = Query(default=None, ge=1)):
    """Продолжить OCR-номера — с фильтром по причине паузы.

    Без ``run_id`` поднимаются только задания с ручной паузы (кнопка
    «Пауза OCR»); задания, поставленные на паузу остановкой прогона,
    кнопкой не трогаются — их возвращает возобновление самого прогона
    или явный запрос с ``?run_id=<id прогона>``.
    """

    if run_id is not None:
        resumed = jobs_db.resume_jobs("OCR_NUMBER", pipeline_run_id=run_id)
        return {"resumed": resumed, "run_id": run_id}

    resumed = jobs_db.resume_jobs("OCR_NUMBER", only_unmarked=True)
    return {"resumed": resumed, "run_id": None}


@jobs_router.post(
    "/v1/jobs/qwen/stuck",
    dependencies=[Depends(require_scope("jobs:write"))],
)
def clear_stuck_qwen_jobs(older_than_minutes: int = Query(30, ge=1, le=1440)):
    """
    Снять зависшие задания описания (RUNNING дольше порога).

    Так остаются задания после убитого воркера: модели уже никто не ждёт, а
    строка висит «в работе». Снимаем в CANCELLED, описания не трогаем.
    """

    cancelled = jobs_db.cancel_stale_jobs(
        "QWEN_PHOTO", older_than_minutes=older_than_minutes
    )

    return {
        "cancelled": len(cancelled),
        "job_ids": cancelled,
        "older_than_minutes": older_than_minutes,
    }


@read_router.post("/v1/jobs/qwen/preview", response_model=None)
def preview_qwen_selection(request: QwenSelectionRequest):
    """
    Сколько фото попадёт в запуск описания при выбранных периоде и адресах.

    Ничего не меняет: считает по тем же условиям, что и сами запуски.
    `to_run` — сколько заданий поставит «дополнять» (только без успешного
    описания); «перезаписать» поставит все `photos`.
    """

    photos = qwen_db.photo_ids_in_period(
        date_from=request.date_from,
        date_to=request.date_to,
        date_mode=request.date_mode,
        address_ids=request.address_ids,
    )
    missing = qwen_db.photo_ids_missing_in_period(
        date_from=request.date_from,
        date_to=request.date_to,
        date_mode=request.date_mode,
        limit=5000,
        address_ids=request.address_ids,
    )

    return {
        "photos": len(photos),
        "described": len(photos) - len(missing),
        "missing": len(missing),
        "addresses": len(request.address_ids or []),
        "date_from": str(request.date_from),
        "date_to": str(request.date_to),
        "date_mode": request.date_mode,
    }


@jobs_router.post(
    "/v1/jobs/nl-search",
    status_code=202,
    dependencies=[Depends(require_scope("read"))],
)
def enqueue_nl_search(request: NlSearchRequest):
    """
    Enqueue a natural-language search.

    The QWEN translation runs in the worker; poll GET /v1/jobs/{id} for the
    result ({filters, photo_ids, count}).
    """

    job_id = jobs_db.enqueue("NL_SEARCH", {"query": request.query})
    return {"job_id": job_id}


@jobs_router.get(
    "/v1/jobs/nl-search/{job_id}",
    response_model=None,
    dependencies=[Depends(require_scope("read"))],
)
def get_nl_search(job_id: int):
    """Return an NL-search job (status + result) readable with just `read`."""

    job = jobs_db.get_job(job_id)

    if job is None or job.get("job_type") != "NL_SEARCH":
        raise HTTPException(status_code=404, detail="nl search not found")

    return job


@jobs_router.post(
    "/v1/jobs/assistant-report",
    status_code=202,
    dependencies=[Depends(require_scope("read"))],
)
def enqueue_assistant_report(request: AssistantReportRequest):
    """
    Enqueue the dry-run AI photo report («Собери фотоотчет …»).

    The trigger phrase, the plan and the search run in the worker; poll
    GET /v1/jobs/assistant-report/{job_id} for {plan, photo_ids, count}.
    """

    job_id = jobs_db.enqueue(
        "AI_REPORT",
        {
            "query": request.query,
            "dry_run": True,
            "client": request.client,
            "brand": request.brand,
            "tag": request.tag,
            "date_from": request.date_from,
            "date_to": request.date_to,
        },
    )
    return {"job_id": job_id}


@jobs_router.get(
    "/v1/jobs/assistant-report/{job_id}",
    response_model=None,
    dependencies=[Depends(require_scope("read"))],
)
def get_assistant_report(job_id: int):
    """Return the AI-report job (status, progress, plan and found photos)."""

    job = jobs_db.get_job(job_id)

    if job is None or job.get("job_type") != "AI_REPORT":
        raise HTTPException(status_code=404, detail="assistant report not found")

    return job


@jobs_router.post(
    "/v1/jobs/assistant-report/media",
    status_code=202,
    dependencies=[Depends(require_scope("searches:write"))],
)
def enqueue_assistant_report_media(
    file: UploadFile = File(...),
    date_from: str | None = Form(default=None),
    date_to: str | None = Form(default=None),
):
    """
    Enqueue the dry-run report for an attached photo/video.

    The similar search runs first, then its matches are kept to the period
    from the grid's date filter. Poll GET /v1/jobs/assistant-report/{job_id}.
    """

    kind = media_search.kind_for(file.filename or "")
    limit = (
        media_search.MAX_VIDEO_BYTES
        if kind == "video"
        else media_search.MAX_FILE_BYTES
    )

    try:
        stored = media_search.store_query(
            file.filename,
            file.file,
            max_bytes=limit,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        media_search.verify_media(stored)
    except ValueError as exc:
        media_search.delete_query(stored)

        raise HTTPException(status_code=400, detail=str(exc)) from exc

    job_id = jobs_db.enqueue(
        "AI_REPORT",
        {
            "path": str(stored),
            "filename": stored.name,
            "kind": kind,
            "date_from": date_from,
            "date_to": date_to,
        },
    )

    return {"job_id": job_id, "kind": kind, "filename": stored.name}


@jobs_router.get(
    "/v1/jobs",
    response_model=None,
    dependencies=[Depends(require_scope("jobs:read"))],
)
def list_jobs(
    limit: int = Query(50, ge=1, le=100),
    cursor: int | None = Query(None, ge=1),
):
    items, next_cursor = jobs_db.list_jobs(limit=limit, cursor=cursor)
    return {"items": items, "next_cursor": next_cursor}


@jobs_router.post(
    "/v1/jobs/requeue-stale",
    dependencies=[Depends(require_scope("jobs:write"))],
)
def requeue_stale_jobs(
    older_than_minutes: int = Query(30, ge=0, le=10080),
):
    """
    Recover stale work: queue jobs plus their DINO runs / HYBRID runs.

    Queue recovery alone leaves a crashed run stuck in RUNNING, which would
    block its batch forever.
    """

    return {
        "jobs": jobs_db.requeue_stale(
            older_than_minutes=older_than_minutes
        ),
        "dino_runs": dino_db.requeue_stale_runs(
            older_than_minutes=older_than_minutes
        ),
        "hybrid_runs": hybrid_db.requeue_stale_runs(
            older_than_minutes=older_than_minutes
        ),
    }


@jobs_router.get(
    "/v1/jobs/{job_id}",
    response_model=None,
    dependencies=[Depends(require_scope("jobs:read"))],
)
def get_job(job_id: int):
    job = jobs_db.get_job(job_id)

    if job is None:
        raise HTTPException(status_code=404, detail="job not found")

    return job


@jobs_router.post(
    "/v1/jobs/{job_id}/pause",
    response_model=None,
    dependencies=[Depends(require_scope("jobs:write"))],
)
def pause_job(job_id: int):
    """
    Hold a job.

    A PENDING job is not claimed while it is held; one that is already RUNNING
    notices between batches and waits. The wait is bounded by the worker
    (SCENE_PAUSE_MAX_SECONDS), after which the job fails rather than blocking
    the queue forever.
    """

    job = jobs_db.get_job(job_id)

    if job is None:
        raise HTTPException(status_code=404, detail="job not found")

    if job["job_type"] in {"VIDEO_TRANSCODE", "VIDEO_TRIM", "VIDEO_STORYBOARD", "PHOTO_PREVIEW"}:
        raise HTTPException(
            status_code=409,
            detail="this job cannot be paused; cancel it instead",
        )

    if not jobs_db.mark_paused(job_id):
        raise HTTPException(
            status_code=409,
            detail="job is not pending or running",
        )

    return {"job_id": job_id, "status": "PAUSED"}


@jobs_router.post(
    "/v1/jobs/{job_id}/resume",
    response_model=None,
    dependencies=[Depends(require_scope("jobs:write"))],
)
def resume_job(job_id: int):
    """Release a held job back to the worker."""

    job = jobs_db.get_job(job_id)

    if job is None:
        raise HTTPException(status_code=404, detail="job not found")

    if not jobs_db.mark_resumed(job_id):
        raise HTTPException(status_code=409, detail="job is not paused")

    return {"job_id": job_id, "status": jobs_db.job_status(job_id)}


@jobs_router.post(
    "/v1/jobs/{job_id}/cancel",
    response_model=None,
    dependencies=[Depends(require_scope("jobs:write"))],
)
def cancel_job(job_id: int):
    """
    Cancel a queued, paused, or running job.

    PENDING is never claimed. PAUSED becomes terminal CANCELLED; a running DINO
    job observes cancellation at its next safe checkpoint. Other in-flight
    operations may finish their current step, but mark_done() refuses to publish
    into a cancelled row. A queued/held media search drops its upload because
    the worker that would normally delete it never resumes.

    Unknown job -> 404; a job that already finished -> 409.
    """

    job = jobs_db.get_job(job_id)

    if job is None:
        raise HTTPException(status_code=404, detail="job not found")

    was_queued = (
        job.get("status") in {"PENDING", "PAUSED"}
        and job.get("started_at") is None
    )

    if not jobs_db.mark_cancelled(job_id):
        raise HTTPException(
            status_code=409,
            detail="job is not pending, running, or paused",
        )

    # A media search / AI report cancelled while it was still queued never
    # reaches the worker, so the worker cannot delete the uploaded file: do it
    # here.
    if was_queued and job.get("job_type") in {"MEDIA_SEARCH", "AI_REPORT"}:
        media_search.discard_query_file((job.get("payload") or {}).get("path"))

    return {"job_id": job_id, "status": "CANCELLED"}


# ---------------------------------------------------------------------------
# Smart search by an uploaded photo (transient: the file is deleted by the
# worker once the job finishes)
# ---------------------------------------------------------------------------


def _store_media_query(
    file: UploadFile,
    mode: str,
    *,
    frame_seconds: float | None = None,
) -> dict:
    """Store one uploaded query file, verify it, enqueue MEDIA_SEARCH."""

    kind = media_search.kind_for(file.filename or "")

    limit = (
        media_search.MAX_VIDEO_BYTES
        if kind == "video"
        else media_search.MAX_FILE_BYTES
    )

    try:
        stored = media_search.store_query(
            file.filename,
            file.file,
            max_bytes=limit,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        facts = media_search.verify_media(stored)
    except ValueError as exc:
        media_search.delete_query(stored)

        raise HTTPException(status_code=400, detail=str(exc)) from exc

    payload = {
        "path": str(stored),
        "filename": stored.name,
        "kind": kind,
        "mode": mode,
    }

    if frame_seconds is not None:
        payload["frame_seconds"] = float(frame_seconds)

    job_id = jobs_db.enqueue("MEDIA_SEARCH", payload)

    return {
        "job_id": job_id,
        "kind": kind,
        "mode": mode,
        "filename": file.filename or stored.name,
        "size_bytes": stored.stat().st_size,
        "media": facts,
    }


@searches_router.post(
    "/v1/search/media",
    status_code=202,
    dependencies=[Depends(require_scope("searches:write"))],
)
def search_by_media(file: UploadFile = File(...)):
    """
    Enqueue a search by one uploaded photo or video (авто-режим).

    The file is stored in a dedicated working folder, verified with a real
    decoder (PIL for photos, OpenCV for video) and dropped when it is neither.
    A video longer than the query limit is refused here, with the reason.
    The QWEN description and the photo search run in the worker
    (job_type MEDIA_SEARCH); poll GET /v1/jobs/media-search/{id} for
    {qwen, filters, photo_ids, count, per_frame}.

    The response carries the file's facts so the window can show them before
    the search starts (format, size, and for a video - duration and frames).
    """

    return _store_media_query(file, "auto")


@searches_router.post(
    "/v1/search/media/describe",
    status_code=202,
    dependencies=[Depends(require_scope("searches:write"))],
)
def describe_media(
    file: UploadFile = File(...),
    frame_seconds: float | None = Form(default=None),
):
    """Ручной режим, шаг 1: только описание QWEN (поля для правки).

    Для видео можно указать frame_seconds — тогда описывается только этот кадр.
    """

    if frame_seconds is not None and frame_seconds < 0:
        raise HTTPException(status_code=422, detail="frame_seconds must be >= 0")

    return _store_media_query(file, "describe", frame_seconds=frame_seconds)


@searches_router.post(
    "/v1/search/query",
    status_code=202,
    dependencies=[Depends(require_scope("searches:write"))],
)
def search_by_query(request: SearchQueryRequest):
    """Ручной режим, шаг 2: поиск по уже собранным/поправленным фильтрам."""

    tags: list[str] = []

    for raw in request.tags or []:
        if not isinstance(raw, str):
            continue

        tag = raw.strip()

        if tag and tag not in tags:
            tags.append(tag)

    filters = {
        "q": request.q,
        "client": request.client,
        "brand": request.brand,
        "category": request.category,
        "tags": tags,
        "address": None,
    }

    if not any(
        filters[key] for key in ("q", "client", "brand", "category", "tags")
    ):
        raise HTTPException(status_code=422, detail="empty query")

    job_id = jobs_db.enqueue("MEDIA_SEARCH", {"filters": filters})

    return {"job_id": job_id, "filters": filters}


@searches_router.get(
    "/v1/jobs/media-search/{job_id}",
    response_model=None,
    dependencies=[Depends(require_scope("read"))],
)
def get_media_search(job_id: int):
    """Return a media-search job (status + result), readable with `read`."""

    job = jobs_db.get_job(job_id)

    if job is None or job.get("job_type") != "MEDIA_SEARCH":
        raise HTTPException(status_code=404, detail="media search not found")

    # Без return FastAPI отдаёт `null` (response_model=None), и фронтенд
    # падает на `job.status` вместо того, чтобы показать результат поиска.
    return job


# ---------------------------------------------------------------------------
# Избранные фото (служебная фото-подборка пользователя) — источник:
# диалог «Похожие». Хранение в collection_members (schema/009), отдельной
# таблицы и миграции не требуется.
# ---------------------------------------------------------------------------


def _favorites_body(user_id: str) -> dict:
    collection_id = repository.favorites_collection_id(user_id)
    photo_ids = repository.favorites_photo_ids(user_id)
    return {
        "collection_id": collection_id,
        "photo_ids": photo_ids,
        "count": len(photo_ids),
    }


@searches_router.get(
    "/v1/favorites",
    dependencies=[Depends(require_scope("read"))],
)
def get_favorites(principal=Depends(require_scope("read"))):
    """Избранные фото текущего пользователя (гость не пользуется ими в UI)."""

    user = _require_user(principal)
    return _favorites_body(str(user["user_id"]))


@searches_router.post("/v1/favorites")
def add_favorites(
    request: dict,
    principal=Depends(require_scope("collections:write")),
):
    """Добавить фото в избранное: {"photo_ids": ["PH_…", …]}."""

    user = _require_user(principal)
    raw = request.get("photo_ids") if isinstance(request, dict) else None

    if not isinstance(raw, list) or not raw:
        raise HTTPException(status_code=422, detail="photo_ids must be a non-empty list")

    photo_ids = [_validate_photo_id(str(value)) for value in raw]

    try:
        repository.add_favorite_photos(str(user["user_id"]), photo_ids)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return _favorites_body(str(user["user_id"]))


@searches_router.delete("/v1/favorites/{photo_id}")
def delete_favorite(
    photo_id: str,
    principal=Depends(require_scope("collections:write")),
):
    """Убрать фото из избранного."""

    user = _require_user(principal)
    repository.remove_favorite_photos(
        str(user["user_id"]), [_validate_photo_id(photo_id)]
    )
    return _favorites_body(str(user["user_id"]))


# ---------------------------------------------------------------------------
# Визуальный поиск (CLIP по кропам щитов) — docs/clip_search.txt
# ---------------------------------------------------------------------------


def _clip_error(exc: Exception) -> HTTPException:
    """CLIP-ошибки наружу: путь индекса прячем (redact_paths)."""

    return HTTPException(status_code=503, detail=redact_paths(str(exc)))


@searches_router.get(
    "/v1/search/visual/status",
    dependencies=[Depends(require_scope("read"))],
)
def visual_search_status():
    """Состояние CLIP-индекса: векторы, отставание от БД, сборка."""

    try:
        return clip_service.status()
    except Exception as exc:  # noqa: BLE001 - статус не должен падать
        raise _clip_error(exc) from exc


def _visual_validate(
    top_k: int | None, offset: int = 0, limit: int | None = None
) -> None:
    """Проверить страничные параметры выдачи похожих объявлений.

    Потолка на количество найденных нет: top_k/limit/offset ограничиваются
    только снизу (Query ge=1/ge=0); без параметров выдача не режется.
    """

    for name, value in (("top_k", top_k), ("limit", limit)):
        if value is not None and value < 1:
            raise HTTPException(
                status_code=422, detail=f"{name} must be >= 1"
            )

    if offset < 0:
        raise HTTPException(status_code=422, detail="offset must be >= 0")


@searches_router.get(
    "/v1/search/visual",
    dependencies=[Depends(require_scope("read"))],
)
def visual_search(
    top_k: int | None = Query(None, ge=1),
    region_id: int | None = None,
    photo_id: str | None = None,
    days: int = Query(0, ge=0, le=3650),
    offset: int = Query(0, ge=0),
    limit: int | None = Query(None, ge=1),
    rank: str = Query("client_brand"),
):
    """Похожие кропы для региона или фото (модель не нужна, ~20 мс).

    Ровно один из region_id / photo_id; для фото берётся его первый кроп.
    ``days`` сужает выдачу окном по дате съёмки (taken_at); 0 — всё время.
    Количество найденных не ограничивается: без ``top_k``/``limit`` отдаётся
    вся выдача за период, ``total`` — её полное число для заголовка.
    ``offset``/``limit`` — страница для ленивой подгрузки по скроллу.
    ``rank`` — порядок: ``client_brand`` (выше фото с доминирующим
    клиентом/брендом среди совпадений score>=0.95, затем схожесть)
    или ``score`` (только визуальная схожесть).
    """

    if (region_id is None) == (photo_id is None):
        raise HTTPException(
            status_code=422, detail="specify exactly one of region_id, photo_id"
        )

    _visual_validate(top_k, offset, limit)
    if rank not in {"score", "client_brand"}:
        rank = "client_brand"

    if photo_id is not None:
        photo_id = _validate_photo_id(photo_id)

    try:
        if region_id is not None:
            return clip_service.search_by_region(
                region_id,
                top_k=top_k,
                days=days,
                offset=offset,
                limit=limit,
                rank=rank,
            )
        return clip_service.search_by_photo(
            photo_id,
            top_k=top_k,
            days=days,
            offset=offset,
            limit=limit,
            rank=rank,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=redact_paths(str(exc))) from exc
    except clip_service.ClipIndexUnavailable as exc:
        raise _clip_error(exc) from exc
    except Exception as exc:  # noqa: BLE001 - наружу уходит сообщение без путей
        raise _clip_error(exc) from exc


@searches_router.get(
    "/v1/search/visual/all-ids",
    dependencies=[Depends(require_scope("read"))],
)
def visual_search_all_ids(
    region_id: int | None = None,
    photo_id: str | None = None,
    days: int = Query(0, ge=0, le=3650),
    limit: int | None = Query(None, ge=1),
    rank: str = Query("client_brand"),
):
    """Серверное «Выбрать все» для «Похожих»: photo_id совпадений за период.
    limit — число уже показанных в сетке кропов-совпадений (загруженные
    страницы): выборка ограничивается ими. Без limit — все совпадения.
    Ответ: photo_ids (без дублей, в порядке сходства), count (число фото),
    total (полное число кропов-совпадений за период)."""

    if (region_id is None) == (photo_id is None):
        raise HTTPException(
            status_code=422, detail="specify exactly one of region_id, photo_id"
        )

    if photo_id is not None:
        photo_id = _validate_photo_id(photo_id)

    if rank not in {"score", "client_brand"}:
        rank = "client_brand"

    try:
        return clip_service.all_similar_photo_ids(
            photo_id=photo_id,
            region_id=region_id,
            days=days,
            limit=limit,
            rank=rank,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=redact_paths(str(exc))) from exc
    except clip_service.ClipIndexUnavailable as exc:
        raise _clip_error(exc) from exc
    except Exception as exc:  # noqa: BLE001 - наружу уходит сообщение без путей
        raise _clip_error(exc) from exc


@searches_router.post(
    "/v1/search/visual",
    dependencies=[Depends(require_scope("read"))],
)
async def visual_search_upload(
    file: UploadFile = File(...),
    top_k: int | None = Form(default=None),
    offset: int = Form(default=0, ge=0),
    limit: int | None = Form(default=None, ge=1),
):
    """Похожие кропы для загруженного изображения (CLIP-кодирование, CPU).

    Файл не сохраняется на диск и не создаёт задание: декодируется в памяти
    (PIL), ограничен 10 МБ — как в поиске по медиа.
    """

    _visual_validate(top_k, offset, limit)

    from PIL import Image

    data = await file.read()
    if len(data) > clip_service.UPLOAD_LIMIT_BYTES:
        raise HTTPException(status_code=413, detail="file too large (max 10 MB)")
    if not data:
        raise HTTPException(status_code=422, detail="empty file")

    buffer = BytesIO(data)
    try:
        with Image.open(buffer) as probe:
            probe.convert("RGB").load()
    except Exception as exc:  # noqa: BLE001 - битое изображение = 400
        raise HTTPException(
            status_code=400, detail="not a decodable image"
        ) from exc
    buffer.seek(0)

    try:
        result = clip_service.search_by_image(
            buffer, top_k=top_k, offset=offset, limit=limit
        )
    except clip_service.ClipIndexUnavailable as exc:
        raise _clip_error(exc) from exc
    except Exception as exc:  # noqa: BLE001
        raise _clip_error(exc) from exc

    result["filename"] = file.filename or ""
    return result


# ---------------------------------------------------------------------------
# Upload → INGEST (bounded, decoder-validated)
# ---------------------------------------------------------------------------


@uploads_router.post(
    "/v1/upload",
    status_code=201,
    dependencies=[Depends(require_scope("upload:write"))],
)
def upload_photos(files: list[UploadFile] = File(...)):
    """Store and register uploaded JPEGs through the INGEST pipeline."""

    if not files:
        raise HTTPException(status_code=422, detail="no files provided")

    if len(files) > upload_mod.MAX_FILES:
        raise HTTPException(
            status_code=413,
            detail=f"too many files (max {upload_mod.MAX_FILES})",
        )

    results = [
        upload_mod.ingest_upload(item.filename, item.file) for item in files
    ]

    return {
        "items": results,
        "accepted": sum(1 for item in results if "photo_id" in item),
    }


# ---------------------------------------------------------------------------
# Automation scheduler (settings + one manual tick)
# ---------------------------------------------------------------------------


@read_router.get("/v1/automation", response_model=None)
def get_automation():
    return automation.get_settings()


@jobs_router.put(
    "/v1/automation",
    dependencies=[Depends(require_scope("jobs:write"))],
)
def update_automation(request: AutomationUpdate):
    return automation.update_settings(
        enabled=request.enabled,
        interval_minutes=request.interval_minutes,
        mode=request.mode,
        daily_time=request.daily_time,
        auto_qwen=request.auto_qwen,
    )


@jobs_router.post(
    "/v1/automation/timers",
    dependencies=[Depends(require_scope("jobs:write"))],
)
def create_automation_timer(request: AutomationTimerCreate):
    try:
        timers = automation.add_timer(request.time, enabled=request.enabled)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return {"timers": timers}


@jobs_router.put(
    "/v1/automation/timers/{timer_id}",
    dependencies=[Depends(require_scope("jobs:write"))],
)
def update_automation_timer(timer_id: int, request: AutomationTimerUpdate):
    try:
        timers = automation.set_timer_enabled(timer_id, request.enabled)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    return {"timers": timers}


@jobs_router.delete(
    "/v1/automation/timers/{timer_id}",
    dependencies=[Depends(require_scope("jobs:write"))],
)
def delete_automation_timer(timer_id: int):
    try:
        timers = automation.delete_timer(timer_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    return {"timers": timers}


@read_router.get("/v1/automation/pipeline-profile", response_model=None)
def get_pipeline_profile():
    """Текущий профиль пайплайна; CPU пока недоступен."""

    return automation.get_pipeline_profile()


@jobs_router.put(
    "/v1/automation/pipeline-profile",
    dependencies=[Depends(require_scope("jobs:write"))],
)
def update_pipeline_profile(request: PipelineProfileUpdate):
    try:
        return automation.set_pipeline_profile(request.profile)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@jobs_router.post(
    "/v1/automation/run",
    dependencies=[Depends(require_scope("jobs:write"))],
)
def run_automation(force: bool = Query(False)):
    """Run one scheduler tick now (force ignores enabled/interval)."""

    return automation.run_tick(force=force)


# ---------------------------------------------------------------------------
# Collections / bookmarks
# ---------------------------------------------------------------------------


def _principal_user_id(principal) -> str | None:
    """Owner id for per-user records; None for service tokens / open mode."""

    user = principal.get("user") if principal else None
    return str(user["user_id"]) if user else None


@read_router.get("/v1/collections", response_model=None)
def list_collections(principal=Depends(require_scope("read"))):
    items = repository.list_collections(_principal_user_id(principal))

    # Подборка адресов получает список групп верхней панели (задание, п. 7):
    # панель показывает только подборки, относящиеся к выбранной группе.
    # Клиентские подборки групп не имеют — они видны в любом режиме.
    address_items = [item for item in items if item.get("scope") == "addresses"]

    if address_items:
        members = repository.collection_address_members()
        tabs = {
            row["address_id"]: directory_mod.address_tab(
                row["scope"], row["city"], row["format"]
            )
            for row in directory_mod.list_address_rows()
        }

        for item in address_items:
            groups = set()

            for value in members.get(int(item["collection_id"]), []):
                if not value.lower().startswith("addr:"):
                    continue

                try:
                    address_id = int(value.split(":", 1)[1])
                except ValueError:
                    continue

                tab = tabs.get(address_id)

                if tab:
                    groups.add(tab)

            item["groups"] = sorted(groups)

    return {"items": items}


def _require_member_type(collection: dict, member_type: str) -> None:
    """A collection scope owns exactly one member type."""

    expected = repository.member_type_for_scope(collection.get("scope"))

    if expected and member_type != expected:
        raise HTTPException(
            status_code=422,
            detail=f"collection scope {collection.get('scope')} "
                   f"requires member_type {expected}",
        )


@read_router.get("/v1/collections/{collection_id}/members", response_model=None)
def list_collection_members(
    collection_id: int,
    member_type: str = Query("photo", pattern=r"^(address|client|photo)$"),
    principal=Depends(require_scope("read")),
):
    collection = repository.get_collection(
        collection_id, _principal_user_id(principal)
    )

    if collection is None:
        raise HTTPException(status_code=404, detail="collection not found")

    _require_member_type(collection, member_type)

    return {
        "items": repository.collection_member_values(
            collection_id, member_type
        )
    }


def _is_favorites_collection(collection: dict | None) -> bool:
    """Служебная подборка «Избранные фото» — не обычная пользовательская."""

    return bool(
        collection
        and collection.get("scope") == "photos"
        and collection.get("name") == repository.FAVORITES_COLLECTION_NAME
    )


@collections_router.post("/v1/collections", status_code=201)
def create_collection(
    request: CollectionCreate,
    principal=Depends(require_scope("collections:write")),
):
    # Имя служебной подборки занято: иначе пользовательская подборка с тем же
    # именем стала бы неотличима от хранилища сердечек.
    if (
        request.scope == "photos"
        and request.name.strip().casefold()
        == repository.FAVORITES_COLLECTION_NAME.casefold()
    ):
        raise HTTPException(
            status_code=409,
            detail=f"collection name {repository.FAVORITES_COLLECTION_NAME!r} is reserved",
        )

    return repository.create_collection(
        name=request.name,
        kind=request.kind,
        client=request.client,
        scope=request.scope,
        user_id=_principal_user_id(principal),
    )


@collections_router.delete("/v1/collections/{collection_id}")
def delete_collection(
    collection_id: int,
    principal=Depends(require_scope("collections:write")),
):
    user_id = _principal_user_id(principal)
    collection = repository.get_collection(collection_id, user_id)

    if collection is None:
        raise HTTPException(status_code=404, detail="collection not found")

    # Удаление служебной подборки стёрло бы всё избранное пользователя.
    if _is_favorites_collection(collection):
        raise HTTPException(
            status_code=409,
            detail="favorites collection cannot be deleted",
        )

    if not repository.delete_collection(collection_id, user_id):
        raise HTTPException(status_code=404, detail="collection not found")

    return {"deleted": collection_id}


@collections_router.post("/v1/collections/{collection_id}/members")
def add_collection_members(
    collection_id: int,
    request: CollectionMembersRequest,
    principal=Depends(require_scope("collections:write")),
):
    collection = repository.get_collection(
        collection_id, _principal_user_id(principal)
    )

    if collection is None:
        raise HTTPException(status_code=404, detail="collection not found")

    _require_member_type(collection, request.member_type)

    try:
        added = repository.add_collection_members(
            collection_id,
            member_type=request.member_type,
            values=request.values,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return {"collection_id": collection_id, "added": added}


@collections_router.post("/v1/collections/{collection_id}/members/remove")
def remove_collection_members(
    collection_id: int,
    request: CollectionMembersRequest,
    principal=Depends(require_scope("collections:write")),
):
    collection = repository.get_collection(
        collection_id, _principal_user_id(principal)
    )

    if collection is None:
        raise HTTPException(status_code=404, detail="collection not found")

    _require_member_type(collection, request.member_type)

    removed = repository.remove_collection_members(
        collection_id,
        member_type=request.member_type,
        values=request.values,
    )

    return {"collection_id": collection_id, "removed": removed}


# ---------------------------------------------------------------------------
# Saved searches (bookmarked GRID filters)
# ---------------------------------------------------------------------------


@read_router.get("/v1/searches", response_model=None)
def list_saved_searches(principal=Depends(require_scope("read"))):
    return {"items": repository.list_saved_searches(_principal_user_id(principal))}


@searches_router.post("/v1/searches", status_code=201)
def create_saved_search(
    request: SavedSearchCreate,
    principal=Depends(require_scope("searches:write")),
):
    return repository.create_saved_search(
        name=request.name,
        filters=request.filters,
        user_id=_principal_user_id(principal),
    )


@searches_router.delete("/v1/searches/{search_id}")
def delete_saved_search(
    search_id: int,
    principal=Depends(require_scope("searches:write")),
):
    if not repository.delete_saved_search(
        search_id, _principal_user_id(principal)
    ):
        raise HTTPException(status_code=404, detail="saved search not found")

    return {"deleted": search_id}


# ---------------------------------------------------------------------------
# Client aliases (QWEN client name normalization)
# ---------------------------------------------------------------------------


@read_router.get("/v1/client-aliases", response_model=None)
def list_client_aliases(
    kind: str = Query("client", pattern=r"^(client|brand)$"),
):
    """Справочник алиасов: клиенты (`client`) или бренды (`brand`)."""

    return {"items": repository.list_client_aliases(kind)}


def _actor_name(principal: dict | None) -> str | None:
    if not principal:
        return None
    user = principal.get("user") or {}
    return user.get("name")


@searches_router.get(
    "/v1/client-aliases/qwen-names",
    response_model=None,
    dependencies=[Depends(require_scope("collections:write"))],
)
def list_qwen_client_names():
    """Все названия клиентов/брендов от QWEN в алфавитном порядке."""

    return {"items": repository.list_qwen_client_names()}


@searches_router.get(
    "/v1/client-aliases/audit",
    response_model=None,
    dependencies=[Depends(require_scope("collections:write"))],
)
def list_client_alias_audit(
    limit: int = Query(100, ge=1, le=500),
    kind: str = Query("client", pattern=r"^(client|brand)$"),
):
    """Журнал правок справочника алиасов: кто, что и когда изменил."""

    return {"items": repository.list_client_alias_audit(limit=limit, kind=kind)}


@searches_router.put("/v1/client-aliases")
def upsert_client_alias(
    request: ClientAliasRequest,
    kind: str = Query("client", pattern=r"^(client|brand)$"),
    principal=Depends(require_scope("collections:write")),
):
    return repository.upsert_client_alias(
        request.alias,
        request.canonical,
        kind=kind,
        actor=_actor_name(principal),
    )


@searches_router.delete("/v1/client-aliases")
def delete_client_alias(
    alias: str = Query(..., min_length=1, max_length=200),
    kind: str = Query("client", pattern=r"^(client|brand)$"),
    principal=Depends(require_scope("collections:write")),
):
    if not repository.delete_client_alias(
        alias, kind=kind, actor=_actor_name(principal)
    ):
        raise HTTPException(status_code=404, detail="alias not found")

    return {"deleted": alias, "kind": kind}


# ---------------------------------------------------------------------------
# Per-manager UI state
# ---------------------------------------------------------------------------


def _require_user(principal) -> dict:
    user = principal.get("user") if principal else None

    if not user:
        raise HTTPException(status_code=401, detail="authentication required")

    return user


@read_router.get("/v1/selection", response_model=None)
def get_selection(principal=Depends(require_scope("read"))):
    user = _require_user(principal)
    state = repository.get_manager_selection(str(user["user_id"]))
    return {"state": state or {}}


@searches_router.put("/v1/selection")
def put_selection(
    request: SelectionState,
    principal=Depends(require_scope("collections:write")),
):
    user = _require_user(principal)
    user_id = str(user["user_id"])

    # Merge instead of replace: the grid selection and the display settings are
    # saved by different parts of the UI, and neither may drop the other's keys.
    current = repository.get_manager_selection(user_id)
    current = current if isinstance(current, dict) else {}

    merged = {**current, **request.state}

    # Bound the stored blob so a client cannot write arbitrarily large state.
    if len(json.dumps(merged, ensure_ascii=False)) > 65536:
        raise HTTPException(
            status_code=413,
            detail="selection state is too large",
        )

    repository.save_manager_selection(user_id, merged)
    return {"state": merged}


# ---------------------------------------------------------------------------
# Authentication (users + sessions)
# ---------------------------------------------------------------------------


def _public_user(user: dict) -> dict:
    return {key: value for key, value in user.items() if key != "password_hash"}


def _set_session_cookie(response: Response, token: str) -> None:
    """
    Поставить сессионную куку для чтения.

    HttpOnly — из JS её не прочитать; SameSite=Lax — не уходит с чужих сайтов;
    Secure включается настройкой, когда перед API стоит TLS-прокси. Кука
    принимается только для GET/HEAD (app/api/auth.py).
    """

    from app.api.config import COOKIE_MAX_AGE, COOKIE_SECURE, SESSION_COOKIE

    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=COOKIE_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=COOKIE_SECURE,
        path="/",
    )


@auth_router.post("/v1/auth/login")
def login(payload: LoginRequest, http_request: Request, response: Response):
    from app.api import security

    ip = security.client_ip(http_request)

    # Подбор пароля: после серии неудач с одного адреса вход отклоняется
    # до конца окна (SCENE_LOGIN_LOCKOUT=0 отключает).
    wait = security.login_lockout(ip)

    if wait:
        raise HTTPException(
            status_code=429,
            detail=(
                "слишком много неудачных попыток входа с этого адреса; "
                f"повторите через {wait} с"
            ),
            headers={"Retry-After": str(wait)},
        )

    user = users_db.get_user_by_name(payload.name)

    if user is None or not user["active"]:
        security.record_login_failure(ip, payload.name)
        raise HTTPException(status_code=401, detail="invalid credentials")

    # Fail-closed: an account with no password set cannot log in.
    if not has_password(user.get("password_hash")):
        security.record_login_failure(ip, payload.name)
        raise HTTPException(
            status_code=403,
            detail=(
                "no password set for this account; set one with "
                "scripts/set_password.py"
            ),
        )

    if not verify_password(payload.password, user.get("password_hash")):
        security.record_login_failure(ip, payload.name)
        raise HTTPException(status_code=401, detail="invalid credentials")

    token = users_db.create_session(user["user_id"])

    # Удачный вход обнуляет счётчик ошибок этого адреса: опечатки не должны
    # копить блокировку для того, кто в итоге ввёл верный пароль.
    security.clear_login_failures(ip)

    # Учёт посещений. Ошибка записи не должна ломать вход.
    try:
        from app import visits as visits_mod

        visits_mod.record_visit(
            user_id=user["user_id"], user_name=user["name"], event="login",
        )
    except Exception:  # noqa: BLE001 - logging must never block login
        pass

    _set_session_cookie(response, token)

    return {"token": token, "user": _public_user(user)}


@auth_router.post("/v1/auth/logout")
def logout(
    response: Response,
    authorization: str | None = Header(default=None),
):
    from app.api.config import SESSION_COOKIE

    response.delete_cookie(SESSION_COOKIE, path="/")

    token = None

    if authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()

    return {"logged_out": bool(token and users_db.delete_session(token))}


@auth_router.get("/v1/auth/me", response_model=None)
def me(response: Response, authorization: str | None = Header(default=None)):
    """
    Public: tells the SPA whether login is required and who is logged in.

    Must stay reachable without a token, otherwise an unauthenticated client
    cannot learn that it needs to authenticate.
    """

    principal = resolve_principal(authorization)
    user = principal.get("user") if principal else None

    # Сессия, начатая до появления куки, получит её при следующем открытии:
    # SPA зовёт /auth/me на старте.
    if user is not None:
        token = None

        if authorization and authorization.lower().startswith("bearer "):
            token = authorization.split(" ", 1)[1].strip()

        if token:
            _set_session_cookie(response, token)

    return {"user": user, "auth_enabled": auth_enabled()}


@read_router.get(
    "/v1/users",
    response_model=None,
    dependencies=[Depends(require_scope("users:manage"))],
)
def list_users(active_only: bool = Query(False)):
    """User directory is administrator-only (names, roles, activity)."""

    return {"items": users_db.list_users(active_only=active_only)}


@read_router.get(
    "/v1/visits",
    response_model=None,
    dependencies=[Depends(require_scope("users:manage"))],
)
def list_visits(limit: int = Query(100, ge=1, le=500)):
    """Журнал посещений (входов) — только Администратору."""

    from app import visits as visits_mod

    return {"items": visits_mod.list_visits(limit=limit)}


@users_router.post(
    "/v1/users",
    status_code=201,
    dependencies=[Depends(require_scope("users:manage"))],
)
def create_user(request: UserCreate):
    try:
        return _public_user(
            users_db.create_user(
                name=request.name,
                role=request.role,
                color=request.color,
                password=request.password,
            )
        )
    except ValueError as exc:
        # Явная коллизия имени из users_db.create_user: имя занято даже без
        # учёта регистра («Иван» vs «иван»), кириллица сравнивается как есть.
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:  # unique violation etc.
        # Do not leak driver/DB details to the client.
        raise HTTPException(
            status_code=409,
            detail="cannot create user (name already taken?)",
        ) from exc


@users_router.patch(
    "/v1/users/{user_id}",
    dependencies=[Depends(require_scope("users:manage"))],
)
def update_user(user_id: int, request: UserUpdate):
    user = users_db.get_user(user_id)

    if user is None:
        raise HTTPException(status_code=404, detail="user not found")

    # The seeded Администратор and Гость keep working: archiving them would
    # leave the installation without an administrator or a shared login.
    if request.active is False and users_db.is_builtin_user(user):
        raise HTTPException(
            status_code=400,
            detail="Администратора и Гостя нельзя архивировать",
        )

    try:
        updated = users_db.update_user(
            user_id,
            name=request.name,
            color=request.color,
            role=request.role,
            active=request.active,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    if request.password is not None:
        users_db.set_password(user_id, request.password or None)

    return _public_user(updated)


# ---------------------------------------------------------------------------
# QWEN model selection (runtime setting)
# ---------------------------------------------------------------------------


@read_router.get("/v1/qwen/stats", response_model=None)
def qwen_stats():
    """
    QWEN card: base size + statuses + last run per trigger.

    `photos` is the base (a photo never described has no photo_qwen row, so the
    status counts alone cannot say how much is left); `runs` gives the last
    finished run of each trigger (manual / automation / pipeline).
    """

    result = repository.qwen_stats()
    # Очередь — отдельно от статусов строк: «в работе» считается по заданиям
    # (см. repository.qwen_queue_counts).
    result["queue"] = repository.qwen_queue_counts()
    # Старт/пауза/оценка остатка — для панели запуска описания.
    result["timeline"] = repository.qwen_run_timeline()
    result["failed_photo_ids"] = repository.photo_ids_with_qwen_status("FAILED")

    return result


@read_router.get("/v1/qwen/addresses", response_model=None)
def qwen_address_choices():
    """
    Адреса после HYBRID с числом фото — для выбора адресов в запуске описания.

    Список строится тем же правилом, что адрес в гриде: ручное
    переопределение важнее вердикта HYBRID.
    """

    return {"items": repository.qwen_address_choices()}


@jobs_router.post(
    "/v1/qwen/reset",
    dependencies=[Depends(require_scope("settings:write"))],
)
def reset_qwen_results(request: QwenResetRequest):
    """
    Жёсткий сброс описаний: карточки, история, архивы и разбор кропов.

    Работающие задания снимаются, завершённые убираются из журнала. Фото,
    превью, кропы и распознавание не трогаются: после сброса описание можно
    запускать заново любым режимом. Требует `{"confirm": true}` и пишет
    отчёт `data/reports/qwen_reset_<штамп>.json` до удаления.
    """

    if not request.confirm:
        raise HTTPException(
            status_code=422,
            detail="Сброс удаляет все описания и историю: передайте confirm=true",
        )

    cancelled = jobs_db.cancel_jobs("QWEN_PHOTO")
    jobs_db.clear_finished_jobs("QWEN_PHOTO")

    deleted = qwen_db.reset_all()

    try:
        from app import settings_store

        settings_store.set_value("qwen_paused_at", None)
    except Exception:  # noqa: BLE001
        pass

    import json
    import os
    import tempfile
    from pathlib import Path

    data = Path(os.getenv("SCENE_DATA", "data")).expanduser()
    folder = data / "reports"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    target = folder / f"qwen_reset_{stamp}.json"

    handle, temporary = tempfile.mkstemp(dir=folder, suffix=".tmp")

    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(
                {
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "deleted": deleted,
                    "cancelled_jobs": cancelled,
                },
                stream,
                ensure_ascii=False,
                indent=2,
            )
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise

    return {
        "deleted": deleted,
        "cancelled_jobs": cancelled,
        "report": str(target),
    }


@read_router.get("/v1/hybrid/settings", response_model=None)
def hybrid_settings():
    """Порог уверенности: ниже него фото уходит в «Требуют проверки»."""

    from app.hybrid import config as hybrid_config

    return hybrid_config.resolve_settings()


@read_router.get("/v1/refine/settings", response_model=None)
def refine_settings():
    """
    Настройки этапа «Уточнение» и готовность данных.

    Ручного запуска нет: этап идёт сам после QWEN. Здесь только состояние —
    включён ли, сколько кадров готово (кроп с хешем и описание).
    """

    from app.refine import config as refine_config
    from app.refine.runner import ready_count

    return {**refine_config.resolve_settings(), "photos_ready": ready_count()}


@read_router.get("/v1/refine/rules", response_model=None)
def get_refine_rules():
    from app.refine.rules import get_rules

    return get_rules()


@jobs_router.put(
    "/v1/refine/rules",
    dependencies=[Depends(require_scope("settings:write"))],
)
def update_refine_rules(request: RefineRulesUpdate):
    from app.refine.rules import save_rules

    try:
        return save_rules(request.rules)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@read_router.get("/v1/web-lookup", response_model=None)
def web_lookup_search(q: str = Query(..., min_length=2, max_length=200)):
    """
    Проверить название клиента/бренда в интернете (DuckDuckGo + Wikidata).

    Провайдеры, включение и лимит результатов берутся из правил
    «Уточнения». Ошибки сети не ломают ответ: отдаётся то, что нашлось.
    """

    from app.web_lookup import search

    return {"items": search(q)}


@read_router.post("/v1/refine/preview", response_model=None)
def preview_refine(request: RefinePreviewRequest):
    """Read-only preview of date-scoped description/tag proposals."""

    from collections import Counter

    from app.billboard.phash import from_db
    from app.ingest.database import get_connection
    from app.refine.preview_store import create_preview
    from app.refine.rules import get_rules
    from app.refine.scoped_proposals import EnrichmentFrame, propose_enrichment

    current = get_rules()
    # Одна строка на фото: при нескольких billboard-регионах берём первичный
    # (минимальный region_id), иначе одна карточка дублировалась бы в серии.
    query = """
        SELECT p.photo_id,
               COALESCE(r.photo_taken_at, p.taken_at) AS taken_at,
               r.crop_phash,
               COALESCE((
                   SELECT h.hybrid_final_id
                   FROM public.hybrid_results AS h
                   WHERE h.photo_id = p.photo_id AND h.status = 'DONE'
                   ORDER BY h.finished_at DESC NULLS LAST, h.hybrid_run_id DESC
                   LIMIT 1
               ), '') AS screen,
               q.description, q.tags
        FROM public.photo_regions AS r
        JOIN public.photos AS p ON p.photo_id = r.photo_id
        JOIN public.photo_qwen AS q
          ON q.photo_id = p.photo_id AND q.status = 'DONE'
        WHERE r.kind = 'billboard'
          AND r.region_id = (
              SELECT MIN(r2.region_id)
              FROM public.photo_regions AS r2
              WHERE r2.photo_id = p.photo_id AND r2.kind = 'billboard'
          )
          AND COALESCE(r.photo_taken_at, p.taken_at) >= %s::date
          AND COALESCE(r.photo_taken_at, p.taken_at) < (%s::date + interval '1 day')
        ORDER BY screen, taken_at, p.photo_id
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(query, (request.date_from, request.date_to))
            rows = cur.fetchall()

    frames = [
        EnrichmentFrame(
            photo_id=str(row[0]), taken_at=row[1], crop_dhash=from_db(row[2]),
            screen=row[3], description=row[4], tags=tuple(row[5] or []),
        )
        for row in rows
    ]
    report = propose_enrichment(
        frames,
        max_gap_seconds=current["rules"]["max_gap_seconds"],
        max_dhash_distance=current["rules"]["max_crop_dhash_distance"],
    )
    counts = Counter(key for proposal in report.proposals for key in proposal.changes)
    proposal_source = {frame.photo_id: frame for frame in frames}
    proposals = [
        {
            "photo_id": item.photo_id,
            "changes": item.changes,
            "expected_description": proposal_source[item.photo_id].description,
            "expected_tags": list(proposal_source[item.photo_id].tags),
            "expected_status": "DONE",
        }
        for item in report.proposals
    ]
    token = create_preview(
        proposals=proposals,
        scope={"date_from": request.date_from.isoformat(), "date_to": request.date_to.isoformat()},
        rules_version=current["version"],
    )
    return {
        "rules_version": current["version"],
        **token,
        "date_from": request.date_from,
        "date_to": request.date_to,
        "rows_scanned": len(rows),
        "proposal_photos": len(report.proposals),
        "description_fills": counts["description"],
        "tag_updates": counts["tags"],
        "description_variant_groups": len(report.description_variants),
        "ineligible_pairs": dict(Counter(item["reason"] for item in report.ineligible_pairs)),
        "description_variants": list(report.description_variants[:25]),
        "samples": [
            {"photo_id": item.photo_id, "changes": item.changes}
            for item in report.proposals[:50]
        ],
        "writes_performed": False,
    }


@jobs_router.post(
    "/v1/refine/apply",
    dependencies=[Depends(require_scope("settings:write"))],
)
def apply_refine_preview(request: RefineApplyRequest):
    from app.refine.preview_store import consume_preview

    preview = consume_preview(request.preview_token)
    if preview is None:
        raise HTTPException(status_code=410, detail="preview expired or already used")

    from app.refine.rules import get_rules

    if get_rules()["version"] != preview["rules_version"]:
        raise HTTPException(status_code=409, detail="rules changed; preview again")

    applied = stale = 0
    for proposal in preview["proposals"]:
        if qwen_db.apply_refined_values(
            proposal["photo_id"],
            proposal["changes"],
            reason=f"refine-v{preview['rules_version']}",
            expected_description=proposal["expected_description"],
            expected_tags=proposal["expected_tags"],
        ):
            applied += 1
        else:
            stale += 1

    return {"applied_photos": applied, "stale_skipped": stale, "writes_performed": applied > 0}


@jobs_router.put(
    "/v1/refine/settings",
    dependencies=[Depends(require_scope("settings:write"))],
)
def update_refine_settings(request: RefineSettingsUpdate):
    from app.refine import config as refine_config

    try:
        if request.enabled is not None:
            refine_config.set_enabled(request.enabled)
        if request.gap_seconds is not None:
            refine_config.set_gap_seconds(request.gap_seconds)
        if request.crop_retention_days is not None:
            refine_config.set_retention_days(request.crop_retention_days)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return refine_config.resolve_settings()


@read_router.get("/v1/hybrid/settings/preview", response_model=None)
def preview_hybrid_settings(
    low_score: float = Query(0.85, ge=0, le=1),
    min_margin: float = Query(0.0, ge=0, le=1),
):
    """
    Сколько фото попадёт в «Требуют проверки» при таком пороге.

    Ничего не сохраняет: нужно, чтобы подобрать значение по своему корпусу,
    видя результат до нажатия «Сохранить».
    """

    return {
        "low_score": low_score,
        "min_margin": min_margin,
        "review_count": repository.review_count(low_score, min_margin),
    }


@jobs_router.put(
    "/v1/hybrid/settings",
    dependencies=[Depends(require_scope("settings:write"))],
)
def update_hybrid_settings(request: HybridSettingsUpdate):
    from app.hybrid import config as hybrid_config

    try:
        if request.low_score is not None:
            hybrid_config.set_low_score(request.low_score)
        if request.min_margin is not None:
            hybrid_config.set_min_margin(request.min_margin)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return hybrid_config.resolve_settings()


@read_router.get("/v1/dino/settings", response_model=None)
def dino_settings():
    """Устройство DINO: cpu | gpu | both (без CUDA gpu/both работают на CPU)."""

    from app.dino import config as dino_config

    return dino_config.public_settings()


@jobs_router.put(
    "/v1/dino/settings",
    dependencies=[Depends(require_scope("settings:write"))],
)
def update_dino_settings(request: DinoSettingsUpdate):
    from app.dino import config as dino_config

    try:
        if request.device is not None:
            dino_config.set_device(request.device)
        if request.gpu_ratio is not None:
            dino_config.set_gpu_ratio(request.gpu_ratio)
        if request.workers is not None:
            dino_config.set_workers(request.workers)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return dino_config.public_settings()


@read_router.get("/v1/ocr-number/models", response_model=None)
def ocr_number_models(provider: str | None = None):
    """
    Модели OCR по провайдеру: `ollama` (локально) | `openai` (OpenAI-compatible).

    Без `provider` — провайдер из настроек Нумерации. Список моделей берётся у
    провайдера (Ollama `/api/tags` или `/v1/models`); недоступность провайдера
    — 503, а не пустой список.
    """

    from app.billboard import ocr_config

    from app.qwen import processor as app_qwen

    provider_name = (
        str(provider or "").strip().lower()
        or ocr_config.resolve_ocr_provider()
    )
    if provider_name not in ocr_config.VALID_PROVIDERS:
        raise HTTPException(status_code=422, detail="unknown provider")

    try:
        config = {
            **app_qwen.resolve_settings(),
            "provider": provider_name,
            "base_url": ocr_config.resolve_ocr_base_url(),
            "api_key": ocr_config.resolve_ocr_api_key(),
        }
        models = app_qwen.list_models(config)
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail=f"provider '{provider_name}' unavailable: {exc}",
        ) from exc

    return {
        "provider": provider_name,
        "models": models,
        "providers": list(ocr_config.VALID_PROVIDERS),
        "current_model": ocr_config.resolve_ocr_model(),
        "current_provider": ocr_config.resolve_ocr_provider(),
    }


@read_router.get("/v1/ocr-number/settings", response_model=None)
def ocr_number_settings():
    """Настройки этапа OCR номеров (off — пайплайн работает без него)."""

    from app.billboard import ocr_config

    return ocr_config.resolve_settings()


@jobs_router.put(
    "/v1/ocr-number/settings",
    dependencies=[Depends(require_scope("settings:write"))],
)
def update_ocr_number_settings(request: OcrNumberSettingsUpdate):
    from app.billboard import ocr_config

    try:
        if request.enabled is not None:
            ocr_config.set_enabled(request.enabled)
        if request.mode is not None:
            ocr_config.set_mode(request.mode)
        if request.backend is not None:
            ocr_config.set_backend(request.backend)
        if request.variants is not None:
            ocr_config.set_variants(request.variants)
        if request.provider is not None:
            ocr_config.set_ocr_provider(request.provider)
        if request.model is not None:
            ocr_config.set_ocr_model(request.model)
        if request.base_url is not None:
            ocr_config.set_ocr_base_url(request.base_url)
        if request.api_key is not None:
            ocr_config.set_ocr_api_key(request.api_key)
        if request.workers is not None:
            ocr_config.set_workers(request.workers)
        if request.device is not None:
            ocr_config.set_device(request.device)
        if request.gpu is not None:
            ocr_config.set_gpu(request.gpu)
        if request.gpu_ratio is not None:
            ocr_config.set_gpu_ratio(request.gpu_ratio)
        if request.enhance is not None:
            ocr_config.set_enhance(request.enhance)
        if request.address_ids is not None:
            ocr_config.set_address_ids(request.address_ids)
        if request.numbering_only_enabled is not None:
            ocr_config.set_numbering_only_enabled(request.numbering_only_enabled)
        if request.numbering_only_address_ids is not None:
            ocr_config.set_numbering_only_address_ids(
                request.numbering_only_address_ids
            )
        if request.run_after_sort is not None:
            ocr_config.set_run_after_sort(request.run_after_sort)
        if request.scan_only_new is not None:
            ocr_config.set_scan_only_new(request.scan_only_new)
        if request.deep_scan is not None:
            ocr_config.set_deep_scan(request.deep_scan)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return ocr_config.resolve_settings()


@jobs_router.post(
    "/v1/ocr-number/settings/reset",
    dependencies=[Depends(require_scope("settings:write"))],
)
def reset_ocr_number_settings():
    """Вернуть настройки Нумерации к запомненному снимку (по умолчанию)."""

    from app.billboard import ocr_config

    return ocr_config.reset_settings()


@jobs_router.post(
    "/v1/ocr-number/run",
    status_code=202,
    dependencies=[Depends(require_scope("jobs:write"))],
)
def run_ocr_number(request: OcrNumberRunRequest):
    """
    Ручной запуск OCR номеров (после/вместо сортировки; этап не обязателен).

    Пустой запрос без photo_ids и дат обрабатывает billboard-фото по текущим
    настройкам режима. Этап работает как отдельная очередь-стадия: после Дино,
    перед Гибридой (включено через `ocr_number_run_after_sort` в прогонах).
    """

    from app.billboard import ocr as ocr_module
    from app.billboard import ocr_config

    # Ручной запуск нумерации во время «Обновления базы» запрещён: прогон
    # сам ставит свои OCR-задания по новым правилам (детект → отбор), а
    # параллельный ручной запуск ломает этот порядок. Пауза/остановка
    # прогона не блокируют: active_operation для них возвращает None.
    try:
        from app.runs import coordination

        active = coordination.active_operation()
    except Exception:  # noqa: BLE001 - без БД не мешаем ручному запуску
        active = None

    if active and active.get("kind") == "pipeline":
        raise HTTPException(
            status_code=409,
            detail=(
                "Идёт обновление базы: ручной запуск нумерации недоступен "
                "до завершения, паузы или прерывания прогона"
            ),
        )

    settings = ocr_config.resolve_settings()
    mode = str(request.mode or settings.get("mode") or "off")

    if mode not in ocr_config.VALID_MODES:
        mode = "off"

    address_ids = list(request.address_ids or settings.get("address_ids") or [])
    numbering_enabled = bool(
        request.numbering_only_enabled
        if request.numbering_only_enabled is not None
        else settings.get("numbering_only_enabled")
    )
    numbering_ids = list(
        request.numbering_only_address_ids
        if request.numbering_only_address_ids is not None
        else settings.get("numbering_only_address_ids") or []
    )

    photo_ids: list[str] = []

    if request.photo_ids:
        photo_ids = [str(photo_id) for photo_id in request.photo_ids]
    else:
        pseudo_run = {
            "manifest": {
                "photo_since": str(request.date_from)[:10] if request.date_from else None,
                "photo_cutoff": str(request.date_to)[:10] if request.date_to else None,
            }
        }

        run = pseudo_run if (request.date_from or request.date_to) else None

        photo_ids = ocr_module.select_photo_ids(
            mode=mode,
            run=run,
            address_ids=address_ids,
        )
        photo_ids = ocr_module.merge_numbering_pool(
            photo_ids,
            run=run,
            numbering_ids=numbering_ids if numbering_enabled else [],
        )

    if not photo_ids:
        return {"photos": 0, "jobs": 0, "mode": mode}

    scan_only_new = bool(
        request.scan_only_new
        if request.scan_only_new is not None
        else ocr_config.resolve_scan_only_new()
    )
    deep_scan_enabled = bool(
        request.deep_scan
        if request.deep_scan is not None
        else settings.get("deep_scan")
    )

    if scan_only_new:
        photo_ids = ocr_module.select_new_photos(photo_ids)

    job_ids: list[int] = []

    chunk_size = int(ocr_module.OCR_JOB_CHUNK)

    device = str(
        request.device
        or (
            "gpu"
            if request.gpu
            else "cpu"
            if request.gpu is not None
            else settings.get("device")
        )
        or "cpu"
    )
    if device not in {"cpu", "gpu", "both"}:
        device = "cpu"

    variants = [
        str(variant)
        for variant in (request.variants or settings.get("variants") or ["strip", "edges"])
        if str(variant) in {"strip", "edges", "cv"}
    ]

    job_payload = {
        "photo_ids": photo_ids,
        "mode": mode,
        "backend": str(request.backend or settings.get("backend") or "qwen"),
        "variants": variants,
        "model": str(request.model or "").strip() or ocr_config.resolve_ocr_model(),
        "provider": (str(request.provider or "").strip().lower() or None),
        "workers": int(
            request.workers
            if request.workers is not None
            else settings.get("workers") or ocr_config.default_workers()
        ),
        "device": device,
        "gpu": device in {"gpu", "both"},
        "enhance": ocr_config.resolve_enhance(
            request.enhance if request.enhance is not None else settings.get("enhance")
        ),
        "numbering_only_enabled": numbering_enabled,
        "numbering_only_address_ids": numbering_ids,
        "deep_scan": deep_scan_enabled,
    }

    for index, start in enumerate(range(0, len(photo_ids), chunk_size)):
        chunk = photo_ids[start : start + chunk_size]

        # `both`: каждый job сам делит фото между GPU-потоком и CPU-пулом
        # (доля `gpu_ratio`). Так оба устройства реально работают параллельно
        # даже при одном OCR-воркере очереди.
        if device == "both":
            gpu_ratio = ocr_config.resolve_gpu_ratio(
                request.gpu_ratio
                if request.gpu_ratio is not None
                else settings.get("gpu_ratio")
            )
            device_payload = {
                "device": "both",
                "gpu": True,
                "gpu_ratio": gpu_ratio,
            }
        else:
            device_payload = {
                "device": device,
                "gpu": device == "gpu",
            }

        job_id = jobs_db.enqueue(
            "OCR_NUMBER",
            {
                **job_payload,
                "photo_ids": chunk,
                **device_payload,
            },
        )
        job_ids.append(int(job_id))

    return {
        "photos": len(photo_ids),
        "jobs": len(job_ids),
        "job_ids": job_ids,
        "mode": mode,
    }


@read_router.get("/v1/qwen/settings", response_model=None)
def qwen_settings():
    """Active QWEN provider settings (api key masked)."""

    return qwen.public_settings()


@jobs_router.put(
    "/v1/qwen/settings",
    dependencies=[Depends(require_scope("settings:write"))],
)
def update_qwen_settings(request: QwenSettingsUpdate):
    try:
        return qwen.update_settings(
            provider=request.provider,
            model=request.model,
            base_url=request.base_url,
            api_key=request.api_key,
            keep_alive=request.keep_alive,
            unload_on_idle=request.unload_on_idle,
            billboard_crop_enabled=request.billboard_crop_enabled,
            in_pipeline=request.in_pipeline,
            prompt=request.prompt,
            crop_prompt=request.crop_prompt,
            low_priority=request.low_priority_names,
            forbidden=request.forbidden_words,
            crop_filter=request.crop_filter_enabled,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@read_router.get("/v1/qwen/models", response_model=None)
def qwen_models():
    config = qwen.resolve_settings()

    try:
        available = qwen.list_models(config)
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail=f"provider '{config['provider']}' unavailable: {exc}",
        ) from exc

    return {
        "current": config["model"],
        "provider": config["provider"],
        "available": available,
    }


@jobs_router.put(
    "/v1/qwen/model",
    dependencies=[Depends(require_scope("settings:write"))],
)
def set_qwen_model(request: QwenModelRequest):
    # Идёт через update_settings: модель запоминается для ТЕКУЩЕГО провайдера,
    # поэтому переключение провайдера не теряет выбор другого.
    return qwen.update_settings(model=request.model)


@jobs_router.post(
    "/v1/qwen/unload",
    dependencies=[Depends(require_scope("jobs:write"))],
)
def unload_qwen():
    try:
        unloaded = qwen.unload_model()
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail=f"ollama unavailable: {exc}",
        ) from exc

    if not unloaded:
        return {
            "status": "not_applicable",
            "provider": qwen.resolve_settings()["provider"],
        }

    return {"status": "unloaded", "model": qwen.resolve_model()}


# --- working (source) folder for INGEST -------------------------------------


@read_router.get("/v1/ingest/folder", response_model=None)
def get_ingest_folder():
    """Configured working folder plus its preliminary photo/video statistics."""

    return sources.folder_state()


@read_router.get("/v1/ingest/folder/monthly", response_model=None)
def get_ingest_folder_monthly():
    """Месяцы по дате съёмки из базы — без файлового обхода папки."""

    return sources.folder_monthly()


@jobs_router.put(
    "/v1/ingest/folder",
    dependencies=[Depends(require_scope("jobs:write"))],
)
def update_ingest_folder(request: SourcePathRequest):
    """Validate and persist the working folder (recursive count + MB)."""

    return sources.set_folder(request.path)


@jobs_router.post(
    "/v1/ingest/scan",
    dependencies=[Depends(require_scope("jobs:write"))],
)
def scan_ingest_folder(request: SourcePathRequest):
    """Shallow photo/video count and size check; never decodes or saves."""

    directory = sources.resolve_directory(request.path)

    # Дельта к прошлой инспекции: сколько фото и видео появилось в папке
    # после неё (по ctime), чтобы до запуска было видно, что добавится.
    return sources.folder_stats(
        directory,
        since=request.date_from,
        until=request.date_to,
        appeared_after=sources.last_ingest_finished_at(directory),
    )


@jobs_router.post(
    "/v1/previews/backfill",
    dependencies=[Depends(require_scope("jobs:write"))],
)
def queue_missing_previews(
    limit: int = Query(500, ge=1, le=5000),
    request: PreviewBackfillRequest | None = Body(default=None),
):
    """
    Queue a bounded page of registered photos without a preview record.

    With a `{"photo_ids": [...]}` body only those photos are considered —
    the "пересоздать превью по photo_id" path after preview files were
    cleared. Photos whose original is unavailable are reported in
    `originals_missing` and never queued.
    """

    from app.preview.queue import enqueue_missing_previews

    return enqueue_missing_previews(
        limit=limit,
        photo_ids=request.photo_ids if request and request.photo_ids else None,
    )


@read_router.get("/v1/previews/inventory", response_model=None)
def get_previews_inventory() -> dict:
    """
    Сколько превью создано, сколько они занимают и какие остались без
    оригиналов (с причинами).

    Обход каталогов и `stat` по файлам — секунды; выполняется по кнопке
    инспектора, в списке фото не участвует. Пути файлов наружу не отдаются:
    только `photo_id`, причина и размер.
    """

    from app.preview import inventory

    return inventory.scan()


@jobs_router.post(
    "/v1/previews/orphans/purge",
    dependencies=[Depends(require_scope("settings:write"))],
)
def purge_orphan_previews() -> dict:
    """
    Удалить превью без оригиналов (записи и файлы).

    Чистятся только безопасные причины: записи фото нет или оригинал удалён
    при живом каталоге. Отключённый том, отсутствующий каталог и путь вне
    корней пропускаются — иначе одна отмонтированная папка стёрла бы весь
    корпус превью. Перед удалением пишется отчёт в `data/reports`.
    """

    from app.preview import inventory

    return inventory.purge_orphans()


@jobs_router.post(
    "/v1/ingest/run",
    dependencies=[Depends(require_scope("jobs:write"))],
)
def run_ingest(request: SourceRunRequest):
    """
    Enqueue an INGEST job for the working folder.

    The scan itself runs in the worker (hashing and decoding must not happen
    in a request handler). An active job for the same folder is not
    duplicated. The folder is optional: without it the configured one is used.

    This endpoint only enqueues INGEST_DIR (photo registration + preview
    queue). It never creates DINO/HYBRID batches: sorting is a separate,
    explicit action in «Сортировке».
    """

    directory = sources.resolve_directory(
        request.path or sources.current_folder()
    )
    from app.runs import history as run_history

    # The period belongs in the title: two runs of one folder with different
    # depth are different runs in the history.
    period = ""
    if request.date_from or request.date_to:
        bounds = "—".join(
            value.isoformat() if value else "…"
            for value in (request.date_from, request.date_to)
        )
        mode_label = "съёмка" if request.date_mode == "capture" else "загрузка"
        period = f" ({mode_label}: {bounds})"

    history_id = run_history.create_run(
        kind="ingest",
        mode="manual",
        title=f"Инспектирование: {directory.name}{period}",
        counts={"total": 1},
    )
    job_id = jobs_db.enqueue_ingest(
        str(directory),
        run_history_id=history_id,
        date_from=request.date_from.isoformat() if request.date_from else None,
        date_to=request.date_to.isoformat() if request.date_to else None,
        date_mode=request.date_mode,
    )

    if job_id is None:
        run_history.finish_enqueue(history_id, total=0, skipped=1)
        run_history.update_run(
            history_id,
            status="DONE",
            message="активный ingest этой папки уже запущен; дублирование пропущено",
            finished=True,
        )
    else:
        run_history.add_jobs(history_id, [job_id])
        run_history.finish_enqueue(history_id, total=1)

    return {
        "job_id": job_id,
        "run_history_id": history_id,
        "skipped": job_id is None,
        "directory": str(directory),
    }


# ---------------------------------------------------------------------------
# Resumable pipeline run (schema/031): "Обновление базы".
# The supervisor only enqueues/observes jobs; it runs in a separate worker.
# ---------------------------------------------------------------------------


@jobs_router.post(
    "/v1/recalc/full",
    status_code=202,
    dependencies=[Depends(require_scope("pipeline:write"))],
)
def full_recalc(request: PipelineStartRequest | None = None):
    """One-button full recalculation; thin alias for pipeline FULL_RECHECK."""

    payload = (request or PipelineStartRequest()).model_dump()
    payload.update(
        full_recheck=True,
        scan_days=None,
        skip_qwen=False,
        skip_refine=False,
    )
    return start_pipeline_run(PipelineStartRequest(**payload))


@read_router.get("/v1/pipeline/mode", response_model=None)
def pipeline_mode_settings():
    """Текущий режим пайплайна для переключателя в «Инспекторе»."""

    from app.pipeline import config as pipeline_config

    return pipeline_config.public_settings()


@jobs_router.put(
    "/v1/pipeline/mode",
    dependencies=[Depends(require_scope("settings:write"))],
)
def update_pipeline_mode(request: PipelineModeRequest):
    """Сохранить режим пайплайна; он применяется к следующему прогону."""

    from app.pipeline import config as pipeline_config

    try:
        mode = pipeline_config.set_mode(request.mode)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return {**pipeline_config.public_settings(), "mode": mode}


@jobs_router.post(
    "/v1/pipeline/start",
    status_code=202,
    dependencies=[Depends(require_scope("pipeline:write"))],
)
def start_pipeline_run(request: PipelineStartRequest):
    """Start a fresh run (a stopped run is superseded)."""

    from app.runs import coordination
    from app.supervisor import runs as pipeline_runs

    folder = request.folder or sources.current_folder() or None

    if folder:
        folder = str(sources.resolve_directory(folder))

    try:
        with coordination.launch_guard():
            active = coordination.active_operation()

            if active:
                raise HTTPException(
                    status_code=409,
                    detail=coordination.busy_message(active),
                )

            run = pipeline_runs.create_run(
                mode=request.mode,
                folder=folder,
                skip_qwen=request.skip_qwen,
                skip_refine=request.skip_refine,
                scan_days=request.scan_days,
                full_recheck=request.full_recheck,
                pipeline_mode=request.pipeline_mode,
            )
    except coordination.OperationBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except pipeline_runs.PipelineBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    return run


@jobs_router.post(
    "/v1/pipeline/{run_id}/stop",
    dependencies=[Depends(require_scope("pipeline:write"))],
)
def stop_pipeline_run(run_id: int, principal=Depends(require_scope("pipeline:write"))):
    from app.supervisor import runs as pipeline_runs

    # Имя в журнале: видно, кто приостановил процесс.
    user = principal.get("user") if principal else None
    stopped_by = (user or {}).get("name")

    if not pipeline_runs.request_stop(run_id, stopped_by=stopped_by):
        raise HTTPException(status_code=409, detail="run is not active")

    # Ответ — для интерфейса: манифест в нём не нужен (см. current_pipeline_run).
    return pipeline_runs.get_run_with_stages(run_id, with_manifest=False)


@jobs_router.post(
    "/v1/pipeline/{run_id}/resume",
    dependencies=[Depends(require_scope("pipeline:write"))],
)
def resume_pipeline_run(run_id: int):
    from app.supervisor import runs as pipeline_runs

    try:
        if not pipeline_runs.resume_run(run_id):
            raise HTTPException(status_code=409, detail="run is not stopped")
    except pipeline_runs.PipelineBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    return pipeline_runs.get_run_with_stages(run_id, with_manifest=False)


@read_router.get("/v1/pipeline/current", response_model=None)
def current_pipeline_run():
    """
    Активный прогон со стадиями, иначе последний, иначе null.

    Читается без манифеста (`with_manifest=False`): в нём список ВСЕХ имён
    файлов прогона — на корпусе в 57 тысяч фото это 3,4 МБ JSONB. Шапка
    опрашивает статус каждые 3 секунды и берёт отсюда только `stages` и `stage`,
    а чтение строки с манифестом стоит 0,26 с вместо 0,02 с (аудит 28.10.2026).
    Манифест остаётся супервизору: возобновление прогона читает его как раньше.
    """

    from app.supervisor import runs as pipeline_runs

    run = pipeline_runs.active_run(with_manifest=False) or pipeline_runs.latest_run(
        with_manifest=False
    )

    if run is None:
        return {"run": None}

    return {
        "run": pipeline_runs.get_run_with_stages(
            run["run_id"], with_manifest=False
        )
    }


@read_router.get("/v1/pipeline", response_model=None)
def list_pipeline_runs(limit: int = Query(20, ge=1, le=100)):
    """История прогонов — тоже без манифеста: интерфейс его не показывает."""

    from app.supervisor import runs as pipeline_runs

    items = [
        pipeline_runs.get_run_with_stages(run["run_id"], with_manifest=False)
        for run in pipeline_runs.list_runs(limit=limit, with_manifest=False)
    ]

    return {"items": items}


@read_router.get("/v1/pipeline/{run_id}", response_model=None)
def get_pipeline_run(run_id: int):
    from app.supervisor import runs as pipeline_runs

    run = pipeline_runs.get_run_with_stages(run_id, with_manifest=False)

    if run is None:
        raise HTTPException(status_code=404, detail="run not found")

    return run


# ---------------------------------------------------------------------------
# Address directory (schema/022): legal and simplified names for fingerprints
# ---------------------------------------------------------------------------


def _directory_error(exc: directory_mod.DirectoryError) -> HTTPException:
    """Map a directory validation error to a client error without internals."""

    return HTTPException(status_code=400, detail=str(exc))


@addresses_router.get(
    "/v1/addresses/directory",
    response_model=None,
    dependencies=[Depends(require_scope("read"))],
)
def list_address_directory(scope: str | None = Query(None, pattern="^(screens|other)$")):
    """Адреса закладки справочника; без `scope` — все."""

    return {"items": directory_mod.list_addresses(scope=scope)}


@read_router.get("/v1/addresses/rows")
def list_address_picker_rows():
    """
    Лёгкий список активных адресов с номерами для выбора пула.

    Отдаёт и плоский список, и готовые группы верхней панели справочника:
    экран «Нумерация» выбирает группы целиком или отдельные адреса, не
    загружая счётчики слепков и историю.
    """

    return directory_mod.list_address_rows_grouped()


@read_router.get("/v1/addresses/directory/grouped")
def list_address_sides(scope: str | None = Query(None, pattern="^(screens|other)$")):
    """
    Адреса, сведённые к сторонам: поверхности A(1), A(2), A(3) — одна строка.

    Правило — из проекта «Сайт» (app/api/sides.py): у щита и видеоэкрана A1/A2
    остаются разными сторонами, у остальных форматов поверхности сводятся к
    стороне. Используется переключателем «По сторонам» в справочнике.
    """

    from app.api import sides as sides_mod

    groups = sides_mod.group_surfaces(directory_mod.list_addresses(scope=scope))

    # Закладка, к которой относится сторона: окно сборки слепка показывает
    # адреса только открытой закладки (задание, п. 5а).
    for group in groups:
        group["tab"] = directory_mod.address_tab(
            group["scope"], group["city"], group["format"]
        )

    return {"items": groups}


@addresses_router.put(
    "/v1/photos/{photo_id}/address",
    response_model=None,
    dependencies=[Depends(require_scope("addresses:write"))],
)
def set_photo_address(photo_id: str, request: PhotoAddressRequest):
    """Override the recognised legal address of one photo."""

    photo_id = _validate_photo_id(photo_id)

    if repository.get_photo(photo_id) is None:
        raise HTTPException(status_code=404, detail="photo not found")

    address = directory_mod.get_address(request.address_id)

    if address is None:
        raise HTTPException(status_code=404, detail="address not found")

    # The panel lists active legal addresses only; an override to an archived
    # row would be invisible in the panel but still matched by the grid filter.
    if not address.get("active"):
        raise HTTPException(status_code=422, detail="address is inactive")

    return repository.set_photo_address_override(photo_id, request.address_id)


@addresses_router.delete(
    "/v1/photos/{photo_id}/address",
    response_model=None,
    dependencies=[Depends(require_scope("addresses:write"))],
)
def clear_photo_address(photo_id: str):
    """Drop the manual override; the recognition result applies again."""

    photo_id = _validate_photo_id(photo_id)

    if repository.get_photo(photo_id) is None:
        raise HTTPException(status_code=404, detail="photo not found")

    return {
        "photo_id": photo_id,
        "cleared": repository.clear_photo_address_override(photo_id),
    }


@addresses_router.get(
    "/v1/addresses/unassigned",
    response_model=None,
    dependencies=[Depends(require_scope("read"))],
)
def list_unassigned_fingerprints():
    """
    Fingerprints found on disk that no address owns yet.

    Lets the UI offer the ids that still need a name instead of asking the
    user to type a technical id by hand.
    """

    known = [item["id"] for item in sysinfo.list_fingerprints()]

    return {"items": directory_mod.unassigned_fingerprints(known)}


@addresses_router.post(
    "/v1/addresses/directory",
    status_code=201,
    response_model=None,
    dependencies=[Depends(require_scope("addresses:write"))],
)
def create_address(request: AddressCreate):
    """Create one address (at least one of the two names must be filled)."""

    try:
        return directory_mod.create_address(
            legal_address=request.legal_address,
            simple_address=request.simple_address,
            number=request.number,
            sort_order=request.sort_order,
            scope=request.scope or "other",
        )
    except directory_mod.DirectoryError as exc:
        raise _directory_error(exc) from exc


@addresses_router.put(
    "/v1/addresses/directory/{address_id}",
    response_model=None,
    dependencies=[Depends(require_scope("addresses:write"))],
)
def update_address(address_id: int, request: AddressUpdate):
    """Update the supplied fields; omitted ones keep their value."""

    try:
        updated = directory_mod.update_address(
            address_id,
            legal_address=request.legal_address,
            simple_address=request.simple_address,
            number=request.number,
            active=request.active,
            sort_order=request.sort_order,
        )
    except directory_mod.DirectoryError as exc:
        raise _directory_error(exc) from exc

    if updated is None:
        raise HTTPException(status_code=404, detail="address not found")

    return updated


@addresses_router.delete(
    "/v1/addresses/directory/{address_id}",
    response_model=None,
    dependencies=[Depends(require_scope("addresses:write"))],
)
def delete_address(address_id: int):
    """Delete an address; its fingerprint mappings go with it."""

    if not directory_mod.delete_address(address_id):
        raise HTTPException(status_code=404, detail="address not found")

    return {"address_id": address_id, "deleted": True}


@addresses_router.put(
    "/v1/addresses/directory/{address_id}/fingerprints",
    response_model=None,
    dependencies=[Depends(require_scope("addresses:write"))],
)
def set_address_fingerprints(
    address_id: int,
    request: AddressFingerprintsRequest,
):
    """
    Replace the fingerprint ids of an address (the list is the new set).

    A fingerprint id belongs to one address: ids listed here are moved.
    """

    try:
        updated = directory_mod.set_fingerprints(
            address_id,
            request.fingerprints,
        )
    except directory_mod.DirectoryError as exc:
        raise _directory_error(exc) from exc

    if updated is None:
        raise HTTPException(status_code=404, detail="address not found")

    return updated


# ---------------------------------------------------------------------------
# Fingerprint registry (schema/023): names, versions, archiving
# ---------------------------------------------------------------------------


def _fingerprint_error(exc: fingerprints_mod.FingerprintError) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


@fingerprints_router.get(
    "/v1/fingerprints/registry",
    response_model=None,
    dependencies=[Depends(require_scope("read"))],
)
def list_fingerprint_registry():
    """Registry rows for every known fingerprint, with address and version."""

    return {"items": fingerprints_mod.list_registry()}


@fingerprints_router.post(
    "/v1/fingerprints/sync",
    response_model=None,
    dependencies=[Depends(require_scope("jobs:write"))],
)
def sync_fingerprint_registry():
    """
    Mirror data/fingerprints/*/metadata.json into the registry.

    Idempotent: a second run in a row changes nothing. A new version row is
    written only when a fingerprint was rebuilt with a different photo set.
    """

    return fingerprints_mod.sync_from_disk()


@fingerprints_router.get(
    "/v1/fingerprints/registry/{fingerprint_id}",
    response_model=None,
    dependencies=[Depends(require_scope("read"))],
)
def get_fingerprint_registry(fingerprint_id: str):
    try:
        item = fingerprints_mod.get_fingerprint(fingerprint_id)
    except fingerprints_mod.FingerprintError as exc:
        raise _fingerprint_error(exc) from exc

    if item is None:
        raise HTTPException(status_code=404, detail="fingerprint not found")

    return item


@fingerprints_router.put(
    "/v1/fingerprints/registry/{fingerprint_id}",
    response_model=None,
    dependencies=[Depends(require_scope("jobs:write"))],
)
def update_fingerprint_registry(
    fingerprint_id: str,
    request: FingerprintUpdate,
):
    """Rename, describe, archive or point at a source folder."""

    try:
        updated = fingerprints_mod.update_fingerprint(
            fingerprint_id,
            display_name=request.display_name,
            description=request.description,
            source_folder=request.source_folder,
            active=request.active,
        )
    except fingerprints_mod.FingerprintError as exc:
        raise _fingerprint_error(exc) from exc

    if updated is None:
        raise HTTPException(status_code=404, detail="fingerprint not found")

    # Registry edits (rename, archive, re-enable, source folder) never queue a
    # recognition pass. A hidden or changed fingerprint makes stored verdicts
    # stale, but DINO/HYBRID must be started by the operator from «Сортировка».
    return dict(updated)


@fingerprints_router.delete(
    "/v1/fingerprints/registry/{fingerprint_id}",
    response_model=None,
    dependencies=[Depends(require_scope("settings:write"))],
)
def delete_fingerprint_registry(fingerprint_id: str):
    """
    Delete one fingerprint: registry row, address link and vector files.

    Admin-only: the operation is irreversible (a fingerprint can be rebuilt,
    but its versions and address mapping are gone). Historical DINO/HYBRID
    results keep the id as text and are not touched.
    """

    try:
        deleted = fingerprints_mod.delete_fingerprint(fingerprint_id)
    except fingerprints_mod.FingerprintError as exc:
        raise _fingerprint_error(exc) from exc

    if deleted is None:
        raise HTTPException(status_code=404, detail="fingerprint not found")

    return deleted


@fingerprints_router.get(
    "/v1/fingerprints/registry/{fingerprint_id}/versions",
    response_model=None,
    dependencies=[Depends(require_scope("read"))],
)
def list_fingerprint_versions(fingerprint_id: str):
    """Version journal of one fingerprint, newest first."""

    try:
        versions = fingerprints_mod.list_versions(fingerprint_id)
    except fingerprints_mod.FingerprintError as exc:
        raise _fingerprint_error(exc) from exc

    if versions is None:
        raise HTTPException(status_code=404, detail="fingerprint not found")

    return {"items": versions}


@fingerprints_router.get(
    "/v1/fingerprints/registry/{fingerprint_id}/preview",
    response_model=None,
    dependencies=[Depends(require_scope("read"))],
)
def get_fingerprint_preview(fingerprint_id: str) -> Response:
    """
    The montage of source photos stored with a fingerprint (preview.jpg).

    The builder writes it next to the vectors, so it outlives the source folder.
    404 when the fingerprint has none - built before previews existed and not
    rebuilt since.
    """

    try:
        path = fingerprints_mod.preview_path(fingerprint_id)
    except fingerprints_mod.FingerprintError as exc:
        raise _fingerprint_error(exc) from exc

    if path is None:
        raise HTTPException(status_code=404, detail="preview not found")

    # Rebuilding a fingerprint keeps its id, so the same URL gets new content:
    # it must not be cached.
    return Response(
        content=path.read_bytes(),
        media_type="image/jpeg",
        headers={"Cache-Control": "no-cache"},
    )


# ---------------------------------------------------------------------------
# Building a fingerprint from the window: choose a folder, enqueue the build
# ---------------------------------------------------------------------------


@fingerprints_router.post(
    "/v1/fingerprints/uploads",
    status_code=201,
    response_model=None,
    dependencies=[Depends(require_scope("jobs:write"))],
)
def create_fingerprint_upload():
    """
    Начать удалённую загрузку фотографий для слепка.

    Возвращает билет и лимиты (файлов, размер файла, общий объём). Файлы
    отправляются по одному в `/v1/fingerprints/uploads/{upload_id}/files`;
    сервер складывает их в свою временную папку.
    """

    return fingerprint_uploads.create_session()


@fingerprints_router.post(
    "/v1/fingerprints/uploads/{upload_id}/files",
    status_code=201,
    response_model=None,
    dependencies=[Depends(require_scope("jobs:write"))],
)
def upload_fingerprint_file(
    upload_id: str,
    file: UploadFile = File(...),
):
    """
    Один файл удалённой загрузки.

    Имя очищается, содержимое проверяется декодером, лимиты — по числу файлов,
    размеру файла и общему объёму. Путь строит сервер: папка загрузки задаётся
    билетом, клиентский путь не используется.
    """

    try:
        return fingerprint_uploads.store_file(upload_id, file.filename, file.file)
    except fingerprint_uploads.UploadError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@fingerprints_router.delete(
    "/v1/fingerprints/uploads/{upload_id}",
    status_code=204,
    response_model=None,
    dependencies=[Depends(require_scope("jobs:write"))],
)
def cancel_fingerprint_upload(upload_id: str):
    """Отменить загрузку и удалить временную папку."""

    fingerprint_uploads.delete_session(upload_id)

    return Response(status_code=204)


@fingerprints_router.post(
    "/v1/fingerprints/build",
    status_code=202,
    response_model=None,
    dependencies=[Depends(require_scope("jobs:write"))],
)
def build_fingerprint(request: FingerprintBuildRequest):
    """
    Queue a fingerprint build from a server-side folder or an upload.

    The folder is validated the same way as the INGEST working folder
    (existence, and SCENE_SOURCE_ROOTS when it is set). The build itself runs in
    the worker - it reads every photo and runs DINOv2, which must not happen in
    a request handler. Nothing is copied: the builder reads the folder and keeps
    only the result plus the names and capture dates of the photos used.

    Для удалённой загрузки вместо `folder` передаётся `upload_id`: сервер сам
    находит временную папку, а сборщик удаляет её после задания.
    """

    try:
        fingerprint_id = fingerprints_mod._check_id(request.fingerprint_id)
    except fingerprints_mod.FingerprintError as exc:
        raise _fingerprint_error(exc) from exc

    if request.upload_id:
        try:
            folder = fingerprint_uploads.folder(request.upload_id)
        except fingerprint_uploads.UploadError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        uploaded = fingerprint_uploads.stats(request.upload_id)
        photos = uploaded["files"]
    else:
        folder = sources.resolve_directory(request.folder)
        photos = sources.folder_stats(folder)["files"]

    if not photos:
        raise HTTPException(
            status_code=400,
            detail="в папке нет фотографий",
        )

    # A rebuild must never silently replace vectors. The UI archives the old
    # fingerprint and builds a new id iteration; direct API callers get 409.
    # Checked after the source so a bad folder still reports 400/404 even when
    # the registry is unavailable.
    if not request.replace and fingerprints_mod.get_fingerprint(fingerprint_id):
        raise HTTPException(
            status_code=409,
            detail=(
                f"слепок {fingerprint_id} уже существует; "
                "архивируйте его и выберите новый ID"
            ),
        )

    job_id = jobs_db.enqueue_fingerprint_build(
        fingerprint_id,
        str(folder),
        max_photos=request.max_photos,
        replace=request.replace,
        # Never queue a recognition pass from here: adding or changing a
        # fingerprint must not start DINO/HYBRID. The operator runs the sort
        # explicitly when ready.
        recalculate=False,
        upload_id=request.upload_id,
        version=request.version,
    )

    response = {
        "job_id": job_id,
        "skipped": job_id is None,
        "fingerprint_id": fingerprint_id,
        "photos": photos,
        "max_photos": request.max_photos,
    }

    # Путь серверной папки окно показывает как выбранный; временную папку
    # удалённой загрузки наружу не отдаём — её адрес ничего не значит.
    if not request.upload_id:
        response["folder"] = str(folder)

    return response


def _direct_photo_count(directory: Path) -> int:
    """Photos directly inside *directory* (no recursion): a hint for the picker."""

    try:
        return sum(
            1
            for entry in os.scandir(directory)
            if entry.is_file()
            and Path(entry.name).suffix.lower() in SUPPORTED_EXTENSIONS
        )
    except OSError:
        return 0


@fingerprints_router.get(
    "/v1/fingerprints/browse",
    response_model=None,
    dependencies=[Depends(require_scope("jobs:write"))],
)
def browse_folders(path: str | None = Query(default=None)):
    """
    List sub-folders of a server directory, for the folder picker.

    Without a path it lists the allowed roots (or the home directory when
    SCENE_SOURCE_ROOTS is not configured). This reads directory names only;
    when SCENE_SOURCE_ROOTS is set, nothing outside those roots is listed.
    """

    if path:
        current = sources.resolve_directory(path)
    else:
        roots = SOURCE_ROOTS or [Path.home()]

        return {
            "path": None,
            "parent": None,
            "dirs": [
                {
                    "name": str(root),
                    "path": str(root),
                    "photos": _direct_photo_count(root),
                }
                for root in roots
                if root.is_dir()
            ],
            "photos": 0,
        }

    parent = current.parent

    try:
        entries = sorted(
            (
                entry
                for entry in os.scandir(current)
                if entry.is_dir() and not entry.name.startswith(".")
            ),
            key=lambda entry: entry.name.lower(),
        )
    except OSError as exc:
        raise HTTPException(status_code=400, detail="folder is not readable") from exc

    dirs = []

    for entry in entries:
        child = Path(entry.path)

        # Keep the listing inside the configured roots.
        if SOURCE_ROOTS and not any(
            str(child).startswith(str(root)) for root in SOURCE_ROOTS
        ):
            continue

        dirs.append(
            {
                "name": entry.name,
                "path": entry.path,
                "photos": _direct_photo_count(child),
            }
        )

    return {
        "path": str(current),
        "parent": str(parent) if parent != current else None,
        "dirs": dirs,
        "photos": _direct_photo_count(current),
    }


# The OS folder dialog can only run on the machine that has a desktop session
# (the server, when the browser is used locally). It is off by default: the
# in-app browser works from any client.
MAX_IMPORT_BYTES = 10 * 1024 * 1024

NATIVE_PICKER = os.getenv("SCENE_NATIVE_PICKER", "0").strip().lower() in {
    "1",
    "true",
    "yes",
}


@read_router.get("/v1/fingerprints/picker-capability", response_model=None)
def fingerprint_picker_capability():
    """Whether the server-side system folder dialog can actually open."""

    zenity = shutil.which("zenity")
    has_display = bool(
        os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")
    )
    available = bool(NATIVE_PICKER and zenity and has_display)
    reason = ""

    if not NATIVE_PICKER:
        reason = "системный выбор папки выключен (SCENE_NATIVE_PICKER=1)"
    elif not zenity:
        reason = "zenity не найден на сервере"
    elif not has_display:
        reason = "у службы API нет графической сессии (DISPLAY/WAYLAND_DISPLAY)"

    return {"available": available, "reason": reason}


@fingerprints_router.post(
    "/v1/fingerprints/pick-folder",
    response_model=None,
    dependencies=[Depends(require_scope("jobs:write"))],
)
def pick_folder_native():
    """
    Open the system folder dialog on the server and return the chosen path.

    A browser cannot hand a server-side path to the page, so this is the only
    way to get a literal OS dialog; it needs a desktop session on the server and
    is enabled with SCENE_NATIVE_PICKER=1. The chosen folder is validated with
    the same rules as everywhere else (existence, SCENE_SOURCE_ROOTS).
    """

    if not NATIVE_PICKER:
        raise HTTPException(
            status_code=501,
            detail="системный выбор папки выключен (SCENE_NATIVE_PICKER=1)",
        )

    zenity = shutil.which("zenity")

    if zenity is None:
        raise HTTPException(
            status_code=501,
            detail="zenity не найден на сервере",
        )

    # Служба без графической сессии: zenity не откроет окно, а вернёт тот же
    # код, что и «Отмена». Различаем заранее, чтобы не писать «отменён», когда
    # диалог вообще не мог появиться.
    if not os.getenv("DISPLAY") and not os.getenv("WAYLAND_DISPLAY"):
        raise HTTPException(
            status_code=503,
            detail=(
                "системный диалог недоступен: у службы API нет графической "
                "сессии (DISPLAY/WAYLAND_DISPLAY). Используйте встроенный "
                "браузер папок"
            ),
        )

    try:
        completed = subprocess.run(
            [
                zenity,
                "--file-selection",
                "--directory",
                "--title=Папка с фотографиями для слепка",
            ],
            capture_output=True,
            text=True,
            timeout=600,
        )
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(status_code=504, detail="диалог не был закрыт") from exc

    if completed.returncode != 0:
        # zenity различает отмену и сбой только по stderr: пустой stderr —
        # человек закрыл окно, текст — окно не смогло открыться.
        problem = (completed.stderr or "").strip().splitlines()

        if problem:
            raise HTTPException(
                status_code=503,
                detail=f"системный диалог недоступен: {problem[0][:300]}",
            )

        raise HTTPException(status_code=409, detail="выбор папки отменён")

    chosen = (completed.stdout or "").strip()

    if not chosen:
        raise HTTPException(status_code=409, detail="папка не выбрана")

    return {"path": str(sources.resolve_directory(chosen))}


@fingerprints_router.put(
    "/v1/fingerprints/registry/{fingerprint_id}/address",
    response_model=None,
    dependencies=[Depends(require_scope("addresses:write"))],
)
def set_fingerprint_address(
    fingerprint_id: str,
    request: FingerprintAddressRequest,
):
    """
    Map a fingerprint to a legal address from the directory (or clear it).

    The id comes from the directory dropdown; nothing is typed by hand, so a
    fingerprint can only point at an address that exists.
    """

    try:
        updated = fingerprints_mod.set_address(
            fingerprint_id,
            request.address_id,
        )
    except fingerprints_mod.FingerprintError as exc:
        raise _fingerprint_error(exc) from exc

    if updated is None:
        raise HTTPException(status_code=404, detail="fingerprint not found")

    return updated


@addresses_router.post(
    "/v1/addresses/import",
    response_model=None,
    dependencies=[Depends(require_scope("addresses:write"))],
)
def import_address_directory(
    file: UploadFile = File(...),
    dry_run: bool = Query(False),
    scope: str = Query("other", pattern="^(screens|other)$"),
    numbers_only: bool = Query(False),
):
    """
    Import legal addresses from a spreadsheet (.xls, .xlsx, .xlsm, .csv, .tsv).

    The header row is optional. Existing addresses are matched smartly (legal
    name, simplified name, number, confidently-similar name) and keep their id,
    so photos and fingerprints mapped to them stay mapped; legal name is never
    changed, number from the file is applied when non-empty. Nothing new is
    added: rows without a match in the directory are skipped.

    `numbers_only=1` — режим «только номера»: меняется только
    `address_directory.number`; юридическое/упрощённое название, формат, город,
    закладка и слепки не трогаются. `dry_run=1` показывает сверку без записи.
    """

    try:
        content = file.file.read()
    except OSError as exc:
        raise HTTPException(status_code=400, detail="файл не читается") from exc

    if not content:
        raise HTTPException(status_code=400, detail="пустой файл")

    if len(content) > MAX_IMPORT_BYTES:
        raise HTTPException(status_code=413, detail="файл слишком большой")

    try:
        items = directory_mod.parse_address_table(content, file.filename or "")
    except directory_mod.DirectoryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not items:
        raise HTTPException(status_code=400, detail="в файле нет адресов")

    try:
        # `dry_run=1` — посчитать, что изменится, и ничего не записать.
        # `scope` — закладка, в которую попадут новые адреса (но новых
        # адресов не создаём: `allow_create=False` — только правки найденных).
        result = directory_mod.import_addresses(
            items,
            dry_run=dry_run,
            scope=scope,
            allow_create=False,
            numbers_only=numbers_only,
        )
    except directory_mod.DirectoryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return {"rows": len(items), **result}


@fingerprints_router.post(
    "/v1/fingerprints/build-batch",
    status_code=202,
    response_model=None,
    dependencies=[Depends(require_scope("jobs:write"))],
)
def build_fingerprint_batch(request: FingerprintBatchRequest):
    """
    Queue several fingerprint builds at once.

    Every item becomes its own job, so any number of builder workers can take
    them in parallel (`app.jobs.worker --only FINGERPRINT_BUILD --parallel N`).
    All jobs share a batch id, which the window uses to draw one progress bar;
    GET /v1/fingerprints/batch/{id} reports the aggregate.
    """

    batch_id = uuid.uuid4().hex
    jobs_out = []
    errors = []

    for item in request.items:
        try:
            fingerprint_id = fingerprints_mod._check_id(item.fingerprint_id)
            folder = sources.resolve_directory(item.folder)
        except fingerprints_mod.FingerprintError as exc:
            errors.append({"fingerprint_id": item.fingerprint_id, "error": str(exc)})
            continue
        except HTTPException as exc:
            errors.append(
                {"fingerprint_id": item.fingerprint_id, "error": str(exc.detail)}
            )
            continue

        stats = sources.folder_stats(folder)

        if not stats["files"]:
            errors.append(
                {
                    "fingerprint_id": fingerprint_id,
                    "error": "в папке нет фотографий",
                }
            )
            continue

        if not request.replace and fingerprints_mod.get_fingerprint(fingerprint_id):
            errors.append(
                {
                    "fingerprint_id": fingerprint_id,
                    "error": "ID уже существует; нужен новый ID",
                }
            )
            continue

        job_id = jobs_db.enqueue_fingerprint_build(
            fingerprint_id,
            str(folder),
            max_photos=request.max_photos,
            replace=request.replace,
            batch_id=batch_id,
            recalculate=False,
            version=request.version,
        )

        jobs_out.append(
            {
                "fingerprint_id": fingerprint_id,
                "job_id": job_id,
                "skipped": job_id is None,
                "photos": stats["files"],
            }
        )

    return {
        "batch_id": batch_id,
        "jobs": jobs_out,
        "errors": errors,
    }


@fingerprints_router.get(
    "/v1/fingerprints/batch/{batch_id}",
    response_model=None,
    dependencies=[Depends(require_scope("read"))],
)
def get_fingerprint_batch(batch_id: str):
    """
    Aggregate state of a batch: per-job status and one percentage.

    The percentage is weighted by photos: finished jobs count as complete, so
    the bar moves smoothly even while other jobs are still starting.
    """

    if not re.match(r"^[0-9a-f]{8,64}$", batch_id):
        raise HTTPException(status_code=400, detail="bad batch id")

    batch_jobs = jobs_db.list_batch(batch_id)

    total_units = 0
    done_units = 0
    counts: dict[str, int] = {}

    for job in batch_jobs:
        counts[job["status"]] = counts.get(job["status"], 0) + 1

        progress = job.get("progress") or {}
        units = int(progress.get("total") or 0) or 2
        total_units += units

        if job["status"] == "DONE":
            done_units += units
        elif job["status"] == "RUNNING":
            done_units += int(progress.get("done") or 0)

    percent = round(done_units / total_units * 100, 1) if total_units else 0.0

    return {
        "batch_id": batch_id,
        "total": len(batch_jobs),
        "counts": counts,
        "percent": percent,
        "jobs": [
            {
                "job_id": job["id"],
                "fingerprint_id": (job.get("payload") or {}).get("fingerprint_id"),
                "status": job["status"],
                "progress": job.get("progress"),
                "result": job.get("result"),
                "error_message": job.get("error_message"),
            }
            for job in batch_jobs
        ],
    }


# ---- PCA-отбеливание эмбеддингов -----------------------------------------


@read_router.get("/v1/fingerprints/pca", response_model=None)
def get_pca_status():
    """Статус PCA-отбеливания эмбеддингов: версия, дата, включено/выкл, stale."""

    from app.fingerprint import pca as pca_mod

    return pca_mod.pca_status()


@jobs_router.post(
    "/v1/fingerprints/pca/rebuild",
    dependencies=[Depends(require_scope("jobs:write"))],
)
def rebuild_pca():
    """
    Пересчитать PCA-отбеливание по всем активным слепкам.

    Выполняется синхронно: SVD на ~100к эмбеддингов занимает порядка минуты.
    """

    try:
        from app.core.embedder import SceneEmbedder
        from app.core.config import settings as core_settings
        from app.core.fingerprint import FingerprintManager
        from app.fingerprint import pca as pca_mod
        from app.api import fingerprints as fingerprints_mod

        import numpy as np

        embedder = SceneEmbedder(core_settings)
        manager = FingerprintManager(core_settings, embedder)

        active = fingerprints_mod.active_fingerprint_ids()
        if active is None:
            raise HTTPException(status_code=503, detail="реестр слепков недоступен")

        loaded = []

        for meta in manager.list_fingerprints():
            fid = meta.get("id")
            if not fid:
                continue
            if str(fid) not in active:
                continue

            try:
                data = manager.load(fid)
            except (FileNotFoundError, ValueError, OSError):
                continue

            if not isinstance(data.get("embeddings"), np.ndarray) or data["embeddings"].shape[1] != 768:
                continue

            loaded.append((str(fid), data))

        if not loaded:
            raise HTTPException(status_code=400, detail="нет активных слепков для PCA")

        result = pca_mod.rebuild(loaded)

        return result

    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"PCA не рассчитан: {exc}") from exc


@jobs_router.put(
    "/v1/fingerprints/pca/toggle",
    dependencies=[Depends(require_scope("settings:write"))],
)
def toggle_pca(request: dict):
    """Включить или выключить применение PCA при DINO-сортировке."""

    from app.fingerprint import pca as pca_mod

    flag = request.get("active")

    if not isinstance(flag, bool):
        raise HTTPException(status_code=422, detail="ожидается поле active: bool")

    return pca_mod.set_active(flag)


# ---------------------------------------------------------------------------
# Этап «Арбитраж»: финальный вердикт по номеру + Гибрид + серии
# ---------------------------------------------------------------------------


@jobs_router.post(
    "/v1/arbitration/run",
    response_model=None,
    dependencies=[Depends(require_scope("jobs:write"))],
)
def run_arbitration(request: ArbitrationRunRequest | None = None):
    """
    Арбитраж по готовому HYBRID-прогону: финальный вердикт по номеру таблички,
    Гибриду и сериям. Без `hybrid_run_id` берётся последний завершённый прогон.
    """

    from app.hybrid import arbitration as arbitration_module

    hybrid_run_id = request.hybrid_run_id if request is not None else None

    if hybrid_run_id is None:
        from app.ingest.database import get_connection

        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT hybrid_run_id
                    FROM public.hybrid_runs
                    WHERE status = 'DONE'
                    ORDER BY hybrid_run_id DESC
                    LIMIT 1
                    """
                )
                row = cur.fetchone()

        if row is None:
            raise HTTPException(status_code=422, detail="нет завершённых HYBRID-прогонов")

        hybrid_run_id = int(row[0])

    summary = arbitration_module.arbitrate_run(
        int(hybrid_run_id),
        dry_run=bool(request.dry_run) if request is not None else False,
    )

    return {"hybrid_run_id": int(hybrid_run_id), **summary}


@read_router.get(
    "/v1/arbitration/overloads",
    response_model=None,
)
def arbitration_overloads():
    """Переключатели overload-правил арбитража (вкладка «Арбитраж»)."""

    from app.hybrid import overloads as overloads_module

    return overloads_module.public_overload_settings()


@jobs_router.put(
    "/v1/arbitration/overloads",
    response_model=None,
    dependencies=[Depends(require_scope("settings:write"))],
)
def update_arbitration_overloads(request: ArbitrationOverloadsRequest):
    """Включить/выключить overload-правило для следующих арбитражей."""

    from app.hybrid import overloads as overloads_module

    return overloads_module.set_overload_settings(
        double_plate=request.double_plate,
        dachnaya_vavilova=request.dachnaya_vavilova,
        shared_number_pair=request.shared_number_pair,
        cluster_anchor=request.cluster_anchor,
    )

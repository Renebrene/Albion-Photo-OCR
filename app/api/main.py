"""
FastAPI application for the PhotoBAse web API.

Run:
    uvicorn app.api.main:app --host 127.0.0.1 --port 8000
or:
    python -m app.api.main

Database connection uses INGEST_DB_* (see docs/database_schema.md).

Authentication is enforced by default (fail-closed): bearer tokens from
SCENE_API_TOKENS and user session tokens, each carrying scopes (see
app/api/auth.py). Set SCENE_AUTH_REQUIRED=0 only for trusted local development.
"""

from __future__ import annotations

import re
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
)
from fastapi.staticfiles import StaticFiles

from app.api.auth import validate_token_config
from app.api.compression import SelectiveGZipMiddleware
from app.api.cloud import (
    read_router as cloud_read_router,
    write_router as cloud_write_router,
)
from app.api.config import API_HOST, API_PORT, CORS_ORIGINS, ENABLE_DOCS
from app.api.videos import (
    originals_router as video_originals_router,
    public_router as video_public_router,
    playback_router as video_playback_router,
    read_router as video_read_router,
    write_router as video_write_router,
)
from app.api.backup import (
    read_router as backup_read_router,
    write_router as backup_write_router,
)
from app.api.routes import (
    addresses_router,
    auth_router,
    collections_router,
    fingerprints_router,
    jobs_router,
    originals_router,
    public_router,
    read_router,
    searches_router,
    uploads_router,
    users_router,
)

# Built SPA (frontend/dist). Served when present so production can run from a
# single process; the API keeps its own /api prefix.
SPA_DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"

# Мобильный PWA (mobile/). Раздаётся тем же процессом по адресу /mobile/,
# поэтому запросы к /api остаются same-origin: куки сессии работают, CORS
# не нужен, а `<img src="/api/v1/photos/…/previews/small">` авторизуется
# кукой (её сервер ставит при входе и принимает для GET/HEAD).
MOBILE_DIST = Path(__file__).resolve().parents[2] / "mobile"

# Android Chrome отказывается устанавливать корень `/`: это десктопная SPA
# без web-app manifest, и `Page.getInstallabilityErrors` возвращает
# `no-manifest`. Само мобильное приложение живёт на `/mobile/` и
# устанавливается без ошибок, поэтому смартфон с корня уводим туда.
# `?desktop=1` оставляет возможность открыть полную версию на планшете.
_MOBILE_UA_RE = re.compile(
    r"(Android|iPhone|iPad|iPod|Mobile|Windows Phone|Opera Mini|IEMobile)",
    re.IGNORECASE,
)


def _wants_mobile(request: Request) -> bool:
    """Мобильный браузер, которому нужен установимый PWA-адрес."""

    if request.query_params.get("desktop", "").lower() in {"1", "true", "yes"}:
        return False

    user_agent = request.headers.get("user-agent", "")

    return bool(_MOBILE_UA_RE.search(user_agent))


def create_app() -> FastAPI:
    # Fail fast on a malformed SCENE_API_TOKENS instead of weakening access
    # control silently at request time.
    validate_token_config()

    app = FastAPI(
        title="PhotoBAse API",
        version="0.1.0",
        description=(
            "API over registered photos and videos: metadata, previews, "
            "originals, search, collections, jobs and the user directory. "
            "Authentication is fail-closed; see app/api/auth.py for scopes."
        ),
        # Interactive docs are closed unless SCENE_ENABLE_DOCS=1: the schema
        # enumerates every route, and this API is reachable from a LAN and,
        # through a tunnel, from the internet.
        docs_url="/docs" if ENABLE_DOCS else None,
        redoc_url="/redoc" if ENABLE_DOCS else None,
        openapi_url="/openapi.json" if ENABLE_DOCS else None,
    )

    # Сжатие текстовых и JSON-ответов: бандлы сборки и ответы API. Видео,
    # превью и Range-запросы проходят мимо — по типу содержимого
    # (см. app/api/compression.py). SCENE_API_GZIP=0 выключает.
    app.add_middleware(SelectiveGZipMiddleware)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=CORS_ORIGINS,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def _security_counters(request: Request, call_next):
        from app.api import security

        path = request.url.path

        try:
            if path.startswith("/api/"):
                ip = security.client_ip(request)

                # Ограничение частоты запросов выключено по умолчанию: одна
                # страница грида законно грузит сотни превью. Включается
                # SCENE_API_RATE_LIMIT, когда API открыт наружу.
                if path != "/api/health":
                    wait = security.note_request(ip)

                    if wait:
                        return JSONResponse(
                            status_code=429,
                            headers={"Retry-After": str(wait)},
                            content={"detail": "слишком много запросов"},
                        )

                security.record_request(ip, path)
        except Exception:  # noqa: BLE001 - counters must not break requests
            pass

        return await call_next(request)

    @app.middleware("http")
    async def _static_cache_headers(request: Request, call_next):
        """
        Заголовки кеша для статики SPA.

        Раньше `index.html` и `build.json` отдавались без `Cache-Control`, и
        браузер (или прокси) мог держать их по эвристике: подсказка «Доступна
        новая сборка» повторялась после каждого обновления, потому что вкладка
        снова получала старую оболочку (28.10.2026).
        """

        response = await call_next(request)
        value = static_cache_control(request.url.path)

        if value:
            response.headers.setdefault("Cache-Control", value)

        if request.url.path.startswith("/assets/"):
            response.headers.setdefault("Vary", "Accept-Encoding")

        return response

    @app.middleware("http")
    async def _mobile_root_to_pwa(request: Request, call_next):
        """
        С Android/iOS корень ведёт на устанавливаемый `/mobile/`.

        У корня нет manifest, поэтому Chrome показывает «приложение нельзя
        установить». У `/mobile/` манифест, иконки и service worker полные —
        проверено через CDP `Page.getInstallabilityErrors` (пустой список).
        """

        if (
            request.method in {"GET", "HEAD"}
            and request.url.path in {"/", "/index.html"}
            and _wants_mobile(request)
            and MOBILE_DIST.is_dir()
        ):
            query = request.url.query
            target = "/mobile/" + (f"?{query}" if query else "")

            return RedirectResponse(
                target,
                status_code=302,
                headers={"Vary": "User-Agent"},
            )

        return await call_next(request)

    app.include_router(public_router, prefix="/api")
    app.include_router(read_router, prefix="/api")
    app.include_router(originals_router, prefix="/api")
    app.include_router(jobs_router, prefix="/api")
    app.include_router(collections_router, prefix="/api")
    app.include_router(searches_router, prefix="/api")
    app.include_router(addresses_router, prefix="/api")
    app.include_router(fingerprints_router, prefix="/api")
    app.include_router(uploads_router, prefix="/api")
    app.include_router(cloud_read_router, prefix="/api")
    app.include_router(cloud_write_router, prefix="/api")
    app.include_router(backup_read_router, prefix="/api")
    app.include_router(backup_write_router, prefix="/api")
    app.include_router(auth_router, prefix="/api")
    app.include_router(users_router, prefix="/api")
    app.include_router(video_public_router, prefix="/api")
    app.include_router(video_read_router, prefix="/api")
    app.include_router(video_originals_router, prefix="/api")
    app.include_router(video_write_router, prefix="/api")
    app.include_router(video_playback_router, prefix="/api")

    # Приватная фотобаза не должна индексироваться поисковиками; иначе
    # SPA-фолбэк отдавал HTML вместо robots.txt и Lighthouse видел 39 ошибок.
    @app.get("/robots.txt", include_in_schema=False)
    def robots_txt():
        return PlainTextResponse("User-agent: *\nDisallow: /\n")

    # Корневой health: public_router смонтирован под /api, а /health и
    # /v1/health без этого перехватывал SPA-фолбэк (HTML вместо JSON).
    @app.get("/health", include_in_schema=False)
    @app.get("/v1/health", include_in_schema=False)
    def root_health() -> dict:
        return {"status": "ok", "version": "0.1.0"}

    # Мобильный PWA монтируется до SPA-фолбэка: правила маршрутов проверяются
    # по порядку, и catch-all SPA не должен перехватывать /mobile/*.
    _mount_mobile(app)
    _mount_spa(app)

    return app


def static_cache_control(path: str) -> str | None:
    """
    Cache-Control для статики SPA.

    Оболочка (`/`, `index.html`) и `build.json` не кешируются: после сборки
    имена бандлов меняются, и закешированная оболочка просит файлы, которых уже
    нет (белая страница), а закешированный `build.json` врёт про версию.
    Бандлы содержат хеш в имени, поэтому их можно кешировать навсегда.
    Остальное (logo.png и подобное) — без указаний, их размер не тот, чтобы
    изобретать политику (задание, 28.10.2026).
    """

    if path.startswith("/assets/"):
        return "public, max-age=31536000, immutable"

    if path in ("/", "/index.html", "/build.json"):
        return "no-store, no-cache, must-revalidate, max-age=0"

    # Мобильный PWA (/mobile/). Файлы там без хеша в имени, поэтому бандлы
    # кешируются ненадолго, оболочка — никогда, а service worker обязан
    # ревалидироваться: иначе после обновления браузер держит старый sw.js.
    if path in ("/mobile", "/mobile/", "/mobile/index.html"):
        return "no-store, no-cache, must-revalidate, max-age=0"

    if path == "/mobile/sw.js":
        return "no-cache, must-revalidate, max-age=0"

    # Скрипты и стили без хеша в имени обязаны ревалидироваться: иначе
    # после обновления браузер держит старый main.js (проверено на практике:
    # исправленная подпись дня оставалась прежней из кэша).
    if path.startswith(("/mobile/css/", "/mobile/js/")):
        return "no-cache, must-revalidate, max-age=0"

    if path.startswith(("/mobile/assets/",)):
        return "public, max-age=86400"

    if path == "/mobile/manifest.json":
        return "public, max-age=3600"

    return None


def _mount_mobile(app: FastAPI) -> None:
    """
    Serve the mobile PWA from the same process at /mobile/.

    Отдельный сервер и CORS не нужны: страница и API живут на одном origin,
    поэтому куки сессии и `Authorization` работают как в десктопной SPA.
    """

    if not MOBILE_DIST.is_dir():
        return

    app.mount(
        "/mobile",
        StaticFiles(directory=MOBILE_DIST, html=True),
        name="mobile",
    )


def _mount_spa(app: FastAPI) -> None:
    """
    Serve the built SPA when frontend/dist exists.

    /api routes are registered before this, so they take precedence. Any
    other path falls back to index.html so client-side routing works.
    """

    if not SPA_DIST.is_dir():
        return

    assets = SPA_DIST / "assets"

    if assets.is_dir():
        app.mount("/assets", StaticFiles(directory=assets), name="assets")

    # GET and HEAD: `curl -I /` (and some clients) send HEAD.
    # Документация API: когда она выключена, эти адреса не должны
    # подменяться оболочкой SPA — иначе /docs отдавал бы HTML приложения
    # со статусом 200 и выглядел бы как открытая документация.
    docs_paths = ("docs", "redoc", "openapi.json")

    @app.api_route(
        "/{full_path:path}",
        methods=["GET", "HEAD"],
        include_in_schema=False,
    )
    def spa_fallback(full_path: str):
        if not ENABLE_DOCS and full_path in docs_paths:
            raise HTTPException(status_code=404, detail="not found")

        # Неизвестный /api-путь не должен подменяться оболочкой SPA: клиент
        # вызовет response.json(), получит «<!DOCTYPE html>» и покажет
        # непонятную ошибку вместо «такой ручки нет» (28.11.2026).
        if full_path == "api" or full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="not found")

        candidate = SPA_DIST / full_path

        if full_path and candidate.is_file():
            return FileResponse(candidate)

        # index.html must not be cached: after a rebuild the hashed bundles
        # change, and a cached shell would keep asking for files that no longer
        # exist (a blank page — ровно так «не загружается» сайт после сборки).
        # `no-store` строже, чем `no-cache`: ни браузер, ни прокси не должны
        # держать копию оболочки. Сами бандлы содержат хеш в имени и кешируются
        # StaticFiles надолго.
        return FileResponse(
            SPA_DIST / "index.html",
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                "Pragma": "no-cache",
                "Expires": "0",
            },
        )


app = create_app()


def main() -> None:
    import uvicorn

    uvicorn.run(
        "app.api.main:app",
        host=API_HOST,
        port=API_PORT,
        reload=False,
    )


if __name__ == "__main__":
    main()

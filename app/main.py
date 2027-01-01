"""FastAPI application factory and entrypoint for KeepPlay."""

from __future__ import annotations

import math
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, Response

from . import __version__
from .auth import SecurityHeadersMiddleware, configure_verify_concurrency, read_session_token
from .config import APP_NAME, Settings, ensure_tmp_dir, purge_stale_face_ram_temp, purge_stale_temp
from .crypto import resolve_master_key
from .db import init_db
from .downloader import DownloadWorker
from .editor import EditWorker
from .ingest import IngestWorker
from .proxy import ProxyWorker
from .routes_admin import router as admin_router
from .routes_auth import router as auth_router
from .routes_downloads import router as downloads_router
from .routes_edit import router as edit_router
from .routes_export import router as export_router
from .routes_extras import router as extras_router
from .routes_library import router as library_router
from .routes_compress import router as compress_router
from .routes_media import router as media_router
from .routes_studio import router as studio_router
from .routes_system import router as system_router
from .studio import StudioWorker


# Bulk transfers take as long as the file is large (or as long as playback), so
# their duration says nothing about UI responsiveness. Counting them made every
# upload look like UI pressure and paused background jobs for ~15 s.
_BULK_TRANSFER_MARKERS = ("/upload", "/stream", "/download", "/export", "/zip")


def _is_bulk_transfer(request: Request) -> bool:
    path = request.url.path
    if request.method in ("POST", "PUT") and path.rstrip("/").endswith("/upload"):
        return True
    return any(marker in path for marker in _BULK_TRANSFER_MARKERS[1:])
from .studio_warmup import StudioWarmupCache
from .ai_search import AISearchEngine
from .routes_ai import router as ai_router
from .routes_people import router as people_router
from .semantic_search import SemanticSearchService
from .static_assets import VersionedStaticFiles, compute_asset_token, inject_asset_token
from .thumb_cache import ThumbLRUCache

STATIC_DIR = Path(__file__).resolve().parent / "static"

_UNLOCK_ALLOWED_PREFIXES = (
    "/healthz",
    "/favicon.ico",
    "/static/",
    "/api/system/unlock-status",
    "/api/system/unlock",
)


def create_app(
    settings: Settings | None = None,
    master_key: bytes | None = None,
) -> FastAPI:
    """Create a configured, self-contained KeepPlay FastAPI app."""
    cfg = settings or Settings.from_env()
    cfg.inbox_dir.mkdir(parents=True, exist_ok=True)
    cfg.vault_dir.mkdir(parents=True, exist_ok=True)
    ensure_tmp_dir(cfg)
    init_db(cfg.db_path)
    configure_verify_concurrency(cfg.argon2_max_concurrency)

    if master_key is not None:
        key: bytes | None = master_key
        key_mode = "explicit"
        key_path = cfg.key_file
    else:
        key, key_mode, key_path = resolve_master_key(cfg)

    vault_locked = key is None

    worker = IngestWorker(cfg, key)  # type: ignore[arg-type]
    thumb_cache = ThumbLRUCache()
    studio_warmup = StudioWarmupCache(cfg, key)
    edit_worker = EditWorker(cfg, key, thumb_cache=thumb_cache, warmup_cache=studio_warmup)  # type: ignore[arg-type]
    studio_worker = StudioWorker(cfg, key, warmup_cache=studio_warmup)  # type: ignore[arg-type]
    proxy_worker = ProxyWorker(cfg, key)  # type: ignore[arg-type]
    download_worker = DownloadWorker(cfg, key)
    semantic_service = SemanticSearchService(cfg, key)
    ai_engine = AISearchEngine(cfg, key)
    edit_worker.ai_engine = ai_engine
    edit_worker.semantic_service = semantic_service
    def _on_media_ingested(_mid, _uid):
        from .proxy import notify_proxy_workers
        notify_proxy_workers(str(_mid) if _mid else None)
        semantic_service.notify()
        if _uid is not None:
            ai_engine.notify_owner(int(_uid))
    download_worker.set_on_media_ingested(_on_media_ingested)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        purge_stale_temp(cfg)
        from .ram_staging import cleanup_stale_ram_roots
        cleanup_stale_ram_roots()
        purge_stale_face_ram_temp()  # M2: legacy/plaintext face-scan temps in RAM staging
        from .media_timeline_cache import purge_legacy_plaintext_filmstrips
        purge_legacy_plaintext_filmstrips(cfg.vault_dir)
        from .adaptive_controller import CONTROLLER

        from .adaptive_controller import load_ceiling_overrides

        CONTROLLER.apply_ceilings(*load_ceiling_overrides(cfg.db_path))
        CONTROLLER.start()
        # v1.7.1: first full build of stored People suggestions runs in the background,
        # never on the People request path.
        try:
            from .people_suggestions import build_all_owners_in_background
            build_all_owners_in_background(cfg.db_path)
        except Exception:
            pass
        from .ingest_process import IngestProcess

        ingest_process = IngestProcess(cfg)
        _app.state.ingest_process = ingest_process
        if getattr(_app.state, "separate_ingest", False):
            ingest_process.start()
        edit_worker.start()
        studio_warmup.start()
        studio_worker.start()
        download_worker.start()
        from .worker import BackgroundWorkerProcess
        bg_worker = BackgroundWorkerProcess(cfg, key)
        _app.state.bg_worker = bg_worker
        use_separate_worker = bool(
            getattr(_app.state, "separate_worker", False)
            or getattr(_app.state, "separate_ingest", False)
        )
        if cfg.enable_worker and not _app.state.vault_locked:
            worker.start()
            semantic_service.start()
            if use_separate_worker and bg_worker.start():
                ai_engine._external_worker = bg_worker
                proxy_worker._external_worker = bg_worker
                bg_worker.notify_ai_all()
            else:
                proxy_worker.start()
                ai_engine.start()
                # Boot-unlocked event: drain existing unscanned items for every account.
                ai_engine.notify_all_owners()
        try:
            yield
        finally:
            event_hub = getattr(_app.state, "event_hub", None)
            if event_hub is not None:
                event_hub.close_all()
            bg_worker.stop()
            ai_engine.stop()
            semantic_service.stop()
            worker.stop()
            proxy_worker.stop()
            download_worker.stop()
            studio_worker.stop()
            studio_warmup.stop()
            edit_worker.stop()
            ingest_process.stop()
            from .staging import get_media_stager
            get_media_stager().cleanup_all()

    app = FastAPI(
        title=APP_NAME,
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.settings = cfg
    app.state.master_key = key
    app.state.vault_locked = vault_locked
    app.state.key_mode = key_mode
    app.state.key_path = key_path
    app.state.started_at = time.monotonic()
    app.state.ingest_worker = worker
    app.state.edit_worker = edit_worker
    app.state.studio_warmup = studio_warmup
    app.state.studio_worker = studio_worker
    app.state.proxy_worker = proxy_worker
    app.state.download_worker = download_worker
    app.state.semantic_service = semantic_service
    app.state.ai_engine = ai_engine
    app.state.thumb_cache = thumb_cache
    asset_token = compute_asset_token(STATIC_DIR, __version__) if STATIC_DIR.exists() else __version__
    app.state.asset_token = asset_token

    @app.middleware("http")
    async def _vault_lock_guard(request: Request, call_next):
        if getattr(request.app.state, "vault_locked", False):
            path = request.url.path
            if path != "/" and not any(path.startswith(p) for p in _UNLOCK_ALLOWED_PREFIXES):
                return JSONResponse(
                    status_code=503,
                    content={"detail": "Vault is locked"},
                    headers={"Cache-Control": "private, no-store"},
                )
        import time as _time

        _t0 = _time.perf_counter()
        try:
            return await call_next(request)
        finally:
            # v1.7.1: UI latency signal for the adaptive background controller.
            if request.url.path.startswith("/api/") and not _is_bulk_transfer(request):
                from .adaptive_controller import UI_LATENCY

                UI_LATENCY.record((_time.perf_counter() - _t0) * 1000.0)

    app.add_middleware(SecurityHeadersMiddleware)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
        def _scrub(value):
            if isinstance(value, float) and not math.isfinite(value):
                return str(value)
            if isinstance(value, dict):
                return {k: _scrub(v) for k, v in value.items()}
            if isinstance(value, list):
                return [_scrub(v) for v in value]
            return value

        try:
            errors = jsonable_encoder(exc.errors())
            return JSONResponse(status_code=422, content={"detail": _scrub(errors)})
        except RecursionError:
            return JSONResponse(
                status_code=400,
                content={"detail": "요청 데이터의 중첩이 너무 깊습니다."},
            )

    @app.get("/healthz")
    def healthz() -> dict:
        return {"ok": True, "version": __version__}

    app.include_router(system_router)
    app.include_router(auth_router)
    app.include_router(compress_router)
    app.include_router(media_router)
    app.include_router(library_router)
    app.include_router(edit_router)
    app.include_router(studio_router)
    app.include_router(export_router)
    app.include_router(extras_router)
    app.include_router(downloads_router)
    app.include_router(admin_router)
    app.include_router(ai_router)
    app.include_router(people_router)
    from .routes_events import router as events_router

    app.include_router(events_router)

    if STATIC_DIR.exists():
        app.mount(
            "/static",
            VersionedStaticFiles(directory=str(STATIC_DIR), asset_token=asset_token),
            name="static",
        )

    @app.get("/favicon.ico")
    def favicon() -> Response:
        return Response(status_code=204)

    @app.get("/")
    @app.head("/", include_in_schema=False)
    def index(request: Request) -> Response:
        has_cookie = "1" if read_session_token(request) else "0"
        html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        html = html.replace("__VP_HAS_SESSION__", has_cookie)
        html = html.replace("__VP_ASSET_TOKEN__", asset_token)
        html = inject_asset_token(html, asset_token)
        headers = {"Cache-Control": "private, no-store"}
        if request.method.upper() == "HEAD":
            return Response(status_code=200, media_type="text/html; charset=utf-8", headers=headers)
        return HTMLResponse(content=html, headers=headers)

    return app


def app_factory() -> FastAPI:
    """Factory target for uvicorn --factory app.main:app_factory."""
    app = create_app()
    app.state.separate_ingest = True
    return app

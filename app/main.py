"""FastAPI application factory and entrypoint for VaultPlay."""

from __future__ import annotations

import math
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.responses import HTMLResponse, Response

from . import __version__
from .auth import SecurityHeadersMiddleware, configure_verify_concurrency, read_session_token
from .config import APP_NAME, Settings, ensure_tmp_dir, purge_stale_temp
from .crypto import load_master_key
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
from .routes_media import router as media_router
from .static_assets import VersionedStaticFiles, compute_asset_token, inject_asset_token

STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_app(
    settings: Settings | None = None,
    master_key: bytes | None = None,
) -> FastAPI:
    """Create a configured, self-contained VaultPlay FastAPI app."""
    cfg = settings or Settings.from_env()
    key = master_key if master_key is not None else load_master_key(
        key_file=cfg.key_file,
        key_b64=cfg.key_b64,
    )
    cfg.inbox_dir.mkdir(parents=True, exist_ok=True)
    cfg.vault_dir.mkdir(parents=True, exist_ok=True)
    ensure_tmp_dir(cfg)
    init_db(cfg.db_path)
    configure_verify_concurrency(cfg.argon2_max_concurrency)

    worker = IngestWorker(cfg, key)
    edit_worker = EditWorker(cfg, key)
    proxy_worker = ProxyWorker(cfg, key)
    download_worker = DownloadWorker(cfg, key)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # L2: drop plaintext vp-* leftovers from a previous crash before work starts.
        purge_stale_temp(cfg)
        edit_worker.start()
        download_worker.start()
        if cfg.enable_worker:
            worker.start()
            proxy_worker.start()
        try:
            yield
        finally:
            worker.stop()
            proxy_worker.stop()
            download_worker.stop()
            edit_worker.stop()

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
    app.state.ingest_worker = worker
    app.state.edit_worker = edit_worker
    app.state.proxy_worker = proxy_worker
    app.state.download_worker = download_worker
    # Cache-busting token for /static URLs; recomputed on each process start.
    asset_token = compute_asset_token(STATIC_DIR, __version__) if STATIC_DIR.exists() else __version__
    app.state.asset_token = asset_token

    app.add_middleware(SecurityHeadersMiddleware)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
        # L3: error details echo the rejected input; NaN/Infinity are not valid
        # JSON, so stringify them instead of failing with a 500.
        errors = jsonable_encoder(exc.errors())

        def _scrub(value):
            if isinstance(value, float) and not math.isfinite(value):
                return str(value)
            if isinstance(value, dict):
                return {k: _scrub(v) for k, v in value.items()}
            if isinstance(value, list):
                return [_scrub(v) for v in value]
            return value

        return JSONResponse(status_code=422, content={"detail": _scrub(errors)})

    @app.get("/healthz")
    def healthz() -> dict:
        # Minimal unauthenticated health check: no paths, counts, or secrets.
        return {"ok": True, "version": __version__}

    app.include_router(auth_router)
    app.include_router(media_router)
    app.include_router(library_router)
    app.include_router(edit_router)
    app.include_router(export_router)
    app.include_router(extras_router)
    app.include_router(downloads_router)
    app.include_router(admin_router)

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
        html = inject_asset_token(html, asset_token)
        headers = {"Cache-Control": "private, no-store"}
        if request.method.upper() == "HEAD":
            # HEAD / mirrors GET headers without a body (was 405).
            return Response(status_code=200, media_type="text/html; charset=utf-8", headers=headers)
        return HTMLResponse(content=html, headers=headers)

    return app


def app_factory() -> FastAPI:
    """Factory target for uvicorn --factory app.main:app_factory."""
    return create_app()

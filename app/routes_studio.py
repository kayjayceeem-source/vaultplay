"""KeepPlay v1.1.0 — Editing Studio API routes."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from .auth import AuthenticatedUser, require_user
from .db import db_conn
from .naming import build_content_disposition
from .quotas import enforce_user_quota
from .routes_media import NO_STORE_HEADERS
from .studio import (
    StudioQueueFull,
    StudioRenderRequest,
    delete_user_draft,
    get_user_draft,
    save_user_draft,
)
from .studio_youtube import (
    StudioYouTubeError,
    StudioYouTubeQueueFull,
    StudioYouTubeQuotaExceeded,
    import_youtube_to_library,
)

router = APIRouter(tags=["studio"])


class StudioYouTubeImportRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    url: str = Field(min_length=10, max_length=2048)
    kind: Literal["audio", "video"] = "audio"


class StudioDraftPayload(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    draft: dict[str, Any]


@router.post("/api/v1/studio/render", status_code=202)
def create_studio_render(
    payload: StudioRenderRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    if payload.mode == "save":
        with db_conn(request.app.state.settings.db_path) as con:
            enforce_user_quota(con, user.id, 0)
    worker = request.app.state.studio_worker
    try:
        job = worker.submit_render(user.id, payload)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except StudioQueueFull as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    response.headers.update(NO_STORE_HEADERS)
    return job


@router.get("/api/v1/studio/jobs/{job_id}")
def get_studio_job(
    job_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    worker = request.app.state.studio_worker
    try:
        job = worker.get_job(user.id, job_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    response.headers.update(NO_STORE_HEADERS)
    return job


@router.get("/api/v1/studio/jobs/{job_id}/download")
def download_studio_job(
    job_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_user),
) -> FileResponse:
    worker = request.app.state.studio_worker
    try:
        fpath, fname = worker.get_download_file(user.id, job_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    headers = {
        **NO_STORE_HEADERS,
        "Content-Disposition": build_content_disposition(fname),
    }
    return FileResponse(path=str(fpath), media_type="video/mp4", headers=headers)


@router.post("/api/v1/studio/youtube-import")
def studio_youtube_import(
    payload: StudioYouTubeImportRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    with db_conn(request.app.state.settings.db_path) as con:
        enforce_user_quota(con, user.id, 0)
    try:
        item = import_youtube_to_library(
            settings=request.app.state.settings,
            master_key=request.app.state.master_key,
            owner_id=user.id,
            url=payload.url,
            kind=payload.kind,
        )
    except StudioYouTubeQueueFull as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except StudioYouTubeQuotaExceeded as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc

    except StudioYouTubeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True, "item": item}


@router.get("/api/v1/studio/draft")
def read_studio_draft(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    data = get_user_draft(request.app.state.settings.db_path, user.id)
    response.headers.update(NO_STORE_HEADERS)
    return data or {"draft": None, "updated_at": None}


@router.put("/api/v1/studio/draft")
def write_studio_draft(
    payload: StudioDraftPayload,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    try:
        res = save_user_draft(request.app.state.settings.db_path, user.id, payload.draft)
    except ValueError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    response.headers.update(NO_STORE_HEADERS)
    return res


@router.delete("/api/v1/studio/draft")
def clear_studio_draft(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    delete_user_draft(request.app.state.settings.db_path, user.id)
    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True}

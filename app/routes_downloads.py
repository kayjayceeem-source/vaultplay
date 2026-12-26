"""User-scoped URL download queue endpoints powered by app.downloader."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field

from .auth import AuthenticatedUser, require_user
from .routes_media import NO_STORE_HEADERS

router = APIRouter(prefix="/api/downloads", tags=["downloads"])


class DownloadCreateRequest(BaseModel):
    url: str = Field(min_length=4, max_length=2048)
    preset: str = Field(default="best", pattern="^(best|1080p|720p|mp3)$")
    collection_id: Optional[str] = Field(default=None, max_length=128)
    audio_bitrate: str = Field(default="192k", pattern="^(320k|192k|128k)$")
    allow_playlist: bool = False
    container: str = Field(default="auto", pattern="^(auto|mp4)$")


@router.post("", status_code=201)
def create_download(
    payload: DownloadCreateRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    worker = request.app.state.download_worker
    job = worker.enqueue(
        owner_id=user.id,
        url=payload.url,
        preset=payload.preset,
        options={
            "audio_bitrate": payload.audio_bitrate,
            "allow_playlist": payload.allow_playlist,
            "container": payload.container,
        },
        collection_id=payload.collection_id,
    )
    response.headers.update(NO_STORE_HEADERS)
    return {"job": job}


@router.get("")
def list_downloads(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    worker = request.app.state.download_worker
    jobs = worker.list_jobs(user.id)
    active_count = sum(1 for j in jobs if j["status"] in ("queued", "downloading", "ingesting"))
    response.headers.update(NO_STORE_HEADERS)
    return {"jobs": jobs, "active_count": active_count}


@router.post("/{job_id}/cancel")
def cancel_download(
    job_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    worker = request.app.state.download_worker
    job = worker.cancel(user.id, job_id)
    response.headers.update(NO_STORE_HEADERS)
    return {"job": job}


@router.post("/{job_id}/retry", status_code=201)
def retry_download(
    job_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    worker = request.app.state.download_worker
    job = worker.retry(user.id, job_id)
    response.headers.update(NO_STORE_HEADERS)
    return {"job": job}


@router.delete("/{job_id}")
def delete_download(
    job_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    worker = request.app.state.download_worker
    worker.delete(user.id, job_id)
    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True, "id": job_id}

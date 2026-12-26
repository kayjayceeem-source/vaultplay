"""User-scoped URL download queue endpoints (High-Ceiling MeTube parity + cookies + pagination)."""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, Response, UploadFile
from pydantic import BaseModel, Field, ValidationError

from .auth import AuthenticatedUser, require_user
from .config import make_private_tempdir
from .downloader_options import (
    MAX_COOKIE_BYTES,
    delete_user_cookies,
    detect_url_kind,
    get_user_cookies_status,
    save_user_cookies,
)
from .routes_media import NO_STORE_HEADERS

router = APIRouter(prefix="/api/downloads", tags=["downloads"])

_PRESET_PATTERN = "^(best|2160p|1440p|1080p|720p|480p|360p|audio_best|mp3)$"


class DownloadCreateRequest(BaseModel):
    url: str = Field(min_length=4, max_length=2048)
    preset: str = Field(default="best", pattern=_PRESET_PATTERN)
    collection_id: Optional[str] = Field(default=None, max_length=128)
    audio_bitrate: str = Field(default="192k", pattern="^(320k|256k|192k|128k)$")
    allow_playlist: Optional[bool] = None
    max_items: Optional[int] = Field(default=None, ge=0, le=1_000_000)
    playlist_items: str = Field(default="", max_length=64)
    container: str = Field(default="auto", pattern="^(auto|mp4|mkv|webm)$")
    video_codec: str = Field(default="auto", pattern="^(auto|h264|vp9|av1)$")
    filename_prefix: str = Field(default="", max_length=255)
    embed_subs: bool = False
    sub_langs: str = Field(default="ko,en", max_length=64)
    embed_metadata: bool = True
    sponsorblock: str = Field(default="none", pattern="^(none|sponsor|all)$")
    use_cookies: bool = False
    smart_pacing: bool = True
    extra_flags: str = Field(default="", max_length=512)


class DownloadBatchRequest(BaseModel):
    urls: list[str] = Field(min_length=1)
    preset: str = Field(default="best", pattern=_PRESET_PATTERN)
    collection_id: Optional[str] = Field(default=None, max_length=128)
    audio_bitrate: str = Field(default="192k", pattern="^(320k|256k|192k|128k)$")
    allow_playlist: Optional[bool] = None
    max_items: Optional[int] = Field(default=None, ge=0, le=1_000_000)
    playlist_items: str = Field(default="", max_length=64)
    container: str = Field(default="auto", pattern="^(auto|mp4|mkv|webm)$")
    video_codec: str = Field(default="auto", pattern="^(auto|h264|vp9|av1)$")
    filename_prefix: str = Field(default="", max_length=255)
    embed_subs: bool = False
    sub_langs: str = Field(default="ko,en", max_length=64)
    embed_metadata: bool = True
    sponsorblock: str = Field(default="none", pattern="^(none|sponsor|all)$")
    use_cookies: bool = False
    smart_pacing: bool = True
    extra_flags: str = Field(default="", max_length=512)


def _extract_options(payload: DownloadCreateRequest | DownloadBatchRequest) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "audio_bitrate": payload.audio_bitrate,
        "max_items": payload.max_items,
        "playlist_items": payload.playlist_items,
        "container": payload.container,
        "video_codec": payload.video_codec,
        "filename_prefix": payload.filename_prefix,
        "embed_subs": payload.embed_subs,
        "sub_langs": payload.sub_langs,
        "embed_metadata": payload.embed_metadata,
        "sponsorblock": payload.sponsorblock,
        "use_cookies": payload.use_cookies,
        "smart_pacing": payload.smart_pacing,
        "extra_flags": payload.extra_flags,
    }
    if payload.allow_playlist is not None:
        opts["allow_playlist"] = payload.allow_playlist
    return opts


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
        options=_extract_options(payload),
        collection_id=payload.collection_id,
    )
    response.headers.update(NO_STORE_HEADERS)
    return {"job": job, "url_info": detect_url_kind(payload.url)}


# Generous byte ceiling for one batch request body (URL count itself stays unlimited).
MAX_BATCH_BODY_BYTES = 2 * 1024 * 1024


async def _read_batch_payload(request: Request) -> DownloadBatchRequest:
    """Read and validate a batch body, refusing bodies over MAX_BATCH_BODY_BYTES with 413."""
    too_large = HTTPException(status_code=413, detail="배치 요청 본문이 너무 큽니다 (최대 2 MB).")
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > MAX_BATCH_BODY_BYTES:
                raise too_large
        except ValueError:
            pass
    buf = bytearray()
    async for chunk in request.stream():
        buf.extend(chunk)
        if len(buf) > MAX_BATCH_BODY_BYTES:
            raise too_large
    try:
        data = json.loads(bytes(buf) or b"null")
    except (ValueError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=422, detail="요청 본문이 올바른 JSON이 아닙니다.") from exc
    try:
        return DownloadBatchRequest.model_validate(data)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=json.loads(exc.json())) from exc


@router.post("/batch", status_code=201)
async def create_download_batch(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    payload = await _read_batch_payload(request)
    worker = request.app.state.download_worker
    opts = _extract_options(payload)
    def _enqueue_all() -> tuple[list, list]:
        jobs: list = []
        skipped: list = []
        # One DNS/SSRF verdict per (host, port) for the whole batch.
        host_cache: dict = {}
        for raw_url in payload.urls:
            clean = (raw_url or "").strip()
            if not clean:
                continue
            job = worker.enqueue(
                owner_id=user.id,
                url=clean,
                preset=payload.preset,
                options=opts,
                collection_id=payload.collection_id,
                host_cache=host_cache,
            )
            if job.get("duplicate"):
                skipped.append(job)
            else:
                jobs.append(job)
        return jobs, skipped

    # enqueue does blocking SQLite writes and DNS lookups; keep them off the event loop (R-M1).
    jobs, skipped = await asyncio.to_thread(_enqueue_all)
    if not jobs and not skipped:
        raise HTTPException(status_code=400, detail="유효한 URL이 없습니다.")
    response.headers.update(NO_STORE_HEADERS)
    return {
        "jobs": jobs,
        "count": len(jobs),
        "skipped_duplicates": skipped,
        "skipped_count": len(skipped),
    }


@router.get("")
def list_downloads(
    request: Request,
    response: Response,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    status: str = Query(default="all", pattern="^(all|active|history)$"),
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    worker = request.app.state.download_worker
    data = worker.list_jobs_paginated(user.id, limit=limit, offset=offset, status=status)
    data["youtube_cooldown_sec"] = round(worker.get_youtube_cooldown_remaining(), 1)
    response.headers.update(NO_STORE_HEADERS)
    return data


@router.post("/bulk/clear-done")
def bulk_clear_done(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    deleted = request.app.state.download_worker.clear_by_status(user.id, ("done",))
    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True, "deleted": deleted}


@router.post("/bulk/clear-failed")
def bulk_clear_failed(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    deleted = request.app.state.download_worker.clear_by_status(user.id, ("failed", "canceled"))
    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True, "deleted": deleted}


@router.post("/bulk/cancel-active")
def bulk_cancel_active(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    canceled = request.app.state.download_worker.cancel_active(user.id)
    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True, "canceled": canceled}


@router.post("/pause-all")
def pause_all_downloads(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    res = request.app.state.download_worker.pause_all(user.id)
    response.headers.update(NO_STORE_HEADERS)
    return res


@router.post("/resume-all")
def resume_all_downloads(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    res = request.app.state.download_worker.resume_all(user.id)
    response.headers.update(NO_STORE_HEADERS)
    return res


@router.post("/bulk/retry-failed")
def bulk_retry_failed(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    jobs = request.app.state.download_worker.retry_failed(user.id)
    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True, "jobs": jobs, "count": len(jobs)}


@router.get("/cookies")
def get_cookies_status(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    status = get_user_cookies_status(request.app.state.settings, user.id)
    response.headers.update(NO_STORE_HEADERS)
    return status


@router.post("/cookies")
async def upload_cookies(
    request: Request,
    response: Response,
    file: UploadFile = File(...),
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    raw = await file.read(MAX_COOKIE_BYTES + 1)
    if len(raw) > MAX_COOKIE_BYTES:
        raise HTTPException(status_code=413, detail="쿠키 파일은 최대 512 KB까지 업로드할 수 있습니다.")
    settings = request.app.state.settings
    master_key: bytes = request.app.state.master_key
    tmp_dir = Path(make_private_tempdir(settings, prefix="vp-ck-"))
    try:
        status = save_user_cookies(settings, master_key, user.id, raw, tmp_dir)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    response.headers.update(NO_STORE_HEADERS)
    return status


@router.delete("/cookies")
def remove_cookies(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    deleted = delete_user_cookies(request.app.state.settings, user.id)
    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True, "deleted": deleted, "has_cookies": False}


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

"""User-scoped URL download queue endpoints (High-Ceiling MeTube parity + cookies + pagination)."""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path
from typing import Annotated, Any, Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, Response, UploadFile
from pydantic import BaseModel, Field, ValidationError

import uuid
from .auth import AuthenticatedUser, require_user
from .db import db_conn
from .auth import utc_now_iso
from .download_probe import PROBE_MAX_ITEMS_HARD_CAP, probe_download_url
from .downloader import URLValidationError, validate_download_url
from .downloader_options import normalize_options
from .config import make_private_tempdir
from .downloader_options import (
    MAX_COOKIE_BYTES,
    delete_user_cookies,
    detect_url_kind,
    get_user_cookies_status,
    save_user_cookies,
    cookies_status_with_sites,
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
        cleaned_urls: list[str] = []
        for raw_url in payload.urls:
            clean = (raw_url or "").strip()
            if not clean:
                continue
            try:
                validate_download_url(clean, resolver=getattr(worker, "_url_resolver", None), host_cache=host_cache)
            except URLValidationError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            cleaned_urls.append(clean)
        for clean in cleaned_urls:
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
    group_batches: bool = Query(default=False),
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    worker = request.app.state.download_worker
    data = worker.list_jobs_paginated(
        user.id, limit=limit, offset=offset, status=status, group_batches=group_batches
    )
    rem_cd = round(worker.get_youtube_cooldown_remaining(), 1)
    data["youtube_cooldown_sec"] = rem_cd
    data["yt_cooldown_remaining_sec"] = rem_cd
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
    errors: list[str] = []
    jobs = request.app.state.download_worker.retry_failed(user.id, errors=errors)
    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True, "jobs": jobs, "count": len(jobs), "errors": errors}


class RetryStatusRequest(BaseModel):
    ids: list[Annotated[str, Field(max_length=64)]] = Field(default_factory=list, max_length=5000)


@router.post("/retry-status")
def download_retry_status(
    payload: RetryStatusRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    """Read-only lookup of the current user's tracked retries across pages and batches."""
    worker = request.app.state.download_worker
    jobs = worker.get_retry_jobs(user.id, payload.ids)
    response.headers.update(NO_STORE_HEADERS)
    return {
        "jobs": jobs,
        "all_paused": worker.is_all_paused(user.id),
        "yt_cooldown_remaining_sec": round(worker.get_youtube_cooldown_remaining(), 1),
    }


@router.get("/cookies")
def get_cookies_status(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    status = cookies_status_with_sites(
        request.app.state.settings, getattr(request.app.state, "master_key", None), user.id
    )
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
        save_user_cookies(settings, master_key, user.id, raw, tmp_dir)
        status = cookies_status_with_sites(settings, master_key, user.id)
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




MAX_PRESETS_PER_USER = 30
MAX_PRESET_OPTIONS_BYTES = 4096


class DownloadProbeRequest(BaseModel):
    url: str = Field(min_length=4, max_length=2048)
    max_items: int = Field(default=200, ge=1, le=PROBE_MAX_ITEMS_HARD_CAP)


class DownloadPresetCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    preset: str = Field(default="best", pattern=_PRESET_PATTERN)
    audio_only: bool = False
    collection_id: Optional[str] = Field(default=None, max_length=128)
    audio_bitrate: str = Field(default="192k", pattern="^(320k|256k|192k|128k)$")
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


@router.post("/probe")
async def probe_download(
    payload: DownloadProbeRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    worker = request.app.state.download_worker
    resolver = getattr(worker, "_url_resolver", None)
    cmd_builder = getattr(request.app.state, "download_probe_cmd_builder", None)
    result = await asyncio.to_thread(
        probe_download_url,
        request.app.state.settings,
        user.id,
        payload.url,
        max_items=payload.max_items,
        url_resolver=resolver,
        cmd_builder=cmd_builder,
    )
    response.headers.update(NO_STORE_HEADERS)
    return result


@router.get("/presets")
def list_download_presets(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    with db_conn(request.app.state.settings.db_path) as con:
        rows = con.execute(
            "SELECT id, name, preset, audio_only, collection_id, options_json, created_at, updated_at "
            "FROM download_presets WHERE owner_id = ? ORDER BY created_at DESC, id DESC",
            (user.id,),
        ).fetchall()
    items = []
    for r in rows:
        try:
            opts = json.loads(r["options_json"] or "{}")
        except (ValueError, TypeError):
            opts = {}
        items.append({
            "id": str(r["id"]),
            "name": str(r["name"]),
            "preset": str(r["preset"]),
            "audio_only": bool(r["audio_only"]),
            "collection_id": r["collection_id"],
            "options": opts,
            "created_at": str(r["created_at"]),
            "updated_at": str(r["updated_at"]),
        })
    response.headers.update(NO_STORE_HEADERS)
    return {"presets": items, "total": len(items)}


@router.post("/presets", status_code=201)
def create_download_preset(
    payload: DownloadPresetCreateRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    clean_name = payload.name.strip()
    if not clean_name:
        raise HTTPException(status_code=422, detail="프리셋 이름을 입력해 주세요.")
    eff_preset = "mp3" if (payload.audio_only and payload.preset not in ("mp3", "audio_best")) else payload.preset
    raw_opts = {
        "audio_bitrate": payload.audio_bitrate,
        "container": payload.container,
        "video_codec": payload.video_codec,
        "filename_prefix": payload.filename_prefix,
        "embed_subs": payload.embed_subs,
        "sub_langs": payload.sub_langs,
        "embed_metadata": payload.embed_metadata,
        "sponsorblock": payload.sponsorblock,
        "smart_pacing": payload.smart_pacing,
        "extra_flags": payload.extra_flags,
    }
    try:
        normalized = normalize_options(eff_preset, raw_opts)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    opts_json = json.dumps(normalized, ensure_ascii=False, separators=(",", ":"))
    if len(opts_json.encode("utf-8")) > MAX_PRESET_OPTIONS_BYTES:
        raise HTTPException(status_code=422, detail="프리셋 옵션 크기가 너무 큽니다.")

    now = utc_now_iso()
    pid = uuid.uuid4().hex
    with db_conn(request.app.state.settings.db_path) as con:
        con.execute("BEGIN IMMEDIATE")
        cnt = int(
            con.execute(
                "SELECT COUNT(*) FROM download_presets WHERE owner_id = ?",
                (user.id,),
            ).fetchone()[0]
        )
        if cnt >= MAX_PRESETS_PER_USER:
            raise HTTPException(
                status_code=409,
                detail=f"프리셋은 최대 {MAX_PRESETS_PER_USER}개까지 저장할 수 있습니다.",
            )
        dup = con.execute(
            "SELECT 1 FROM download_presets WHERE owner_id = ? AND LOWER(name) = LOWER(?)",
            (user.id, clean_name),
        ).fetchone()
        if dup is not None:
            raise HTTPException(status_code=409, detail="같은 이름의 프리셋이 이미 있습니다.")
        col_id = payload.collection_id or None
        if col_id is not None:
            col_ok = con.execute(
                "SELECT 1 FROM collections WHERE id = ? AND owner_id = ?",
                (col_id, user.id),
            ).fetchone()
            if col_ok is None:
                raise HTTPException(status_code=404, detail="대상 컬렉션을 찾을 수 없습니다.")
        con.execute(
            "INSERT INTO download_presets (id, owner_id, name, preset, audio_only, collection_id, options_json, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (pid, user.id, clean_name, eff_preset, 1 if payload.audio_only else 0, col_id, opts_json, now, now),
        )

    response.headers.update(NO_STORE_HEADERS)
    return {
        "preset": {
            "id": pid,
            "name": clean_name,
            "preset": eff_preset,
            "audio_only": bool(payload.audio_only),
            "collection_id": col_id,
            "options": normalized,
            "created_at": now,
            "updated_at": now,
        }
    }


@router.delete("/presets/{preset_id}", status_code=204)
def delete_download_preset(
    preset_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_user),
) -> Response:
    with db_conn(request.app.state.settings.db_path) as con:
        cur = con.execute(
            "DELETE FROM download_presets WHERE id = ? AND owner_id = ?",
            (preset_id, user.id),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="프리셋을 찾을 수 없습니다.")
    return Response(status_code=204, headers=NO_STORE_HEADERS)


@router.get("/batches")
def list_download_batches(
    request: Request,
    response: Response,
    limit: int = Query(default=50, ge=1, le=100),
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    batches = request.app.state.download_worker.list_batches(user.id, limit=limit)
    response.headers.update(NO_STORE_HEADERS)
    return {"batches": batches}


@router.get("/batches/{batch_id}/jobs")
def list_download_batch_jobs(
    batch_id: str,
    request: Request,
    response: Response,
    status: str = Query(default="all"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    data = request.app.state.download_worker.list_batch_jobs(
        user.id, batch_id, status=status, limit=limit, offset=offset
    )
    response.headers.update(NO_STORE_HEADERS)
    return data


@router.post("/batches/{batch_id}/pause")
def pause_download_batch(
    batch_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    res = request.app.state.download_worker.pause_batch(user.id, batch_id)
    response.headers.update(NO_STORE_HEADERS)
    return res


@router.post("/batches/{batch_id}/resume")
def resume_download_batch(
    batch_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    res = request.app.state.download_worker.resume_batch(user.id, batch_id)
    response.headers.update(NO_STORE_HEADERS)
    return res


@router.post("/batches/{batch_id}/cancel")
def cancel_download_batch(
    batch_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    res = request.app.state.download_worker.cancel_batch(user.id, batch_id)
    response.headers.update(NO_STORE_HEADERS)
    return res


@router.post("/batches/{batch_id}/retry-failed")
def retry_failed_download_batch(
    batch_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    res = request.app.state.download_worker.retry_failed_batch(user.id, batch_id)
    response.headers.update(NO_STORE_HEADERS)
    return res


@router.post("/{job_id}/prioritize")
def prioritize_download_job(
    job_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    job = request.app.state.download_worker.prioritize_job(user.id, job_id)
    response.headers.update(NO_STORE_HEADERS)
    return {"job": job}


@router.post("/{job_id}/pause")
def pause_download_job(
    job_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    job = request.app.state.download_worker.pause_job(user.id, job_id)
    response.headers.update(NO_STORE_HEADERS)
    return {"job": job}


@router.post("/{job_id}/resume")
def resume_download_job(
    job_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    job = request.app.state.download_worker.resume_job(user.id, job_id)
    response.headers.update(NO_STORE_HEADERS)
    return {"job": job}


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

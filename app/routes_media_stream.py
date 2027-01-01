"""Media Range-decrypted streaming, thumbnails, previews, timeline assets, and crop detection."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from .auth import AuthenticatedUser, require_user
from .config import make_private_tempdir
from .crypto import VaultCryptoError, decrypt_all
from .db import db_conn
from .editor_ffmpeg import FRAME_EXTRACT_SLOTS, detect_black_bars_crop
from .ingest import asset_path
from .media_timeline_cache import (
    get_or_build_filmstrip,
    get_or_build_keyframes,
    get_or_build_waveform,
)
from .preview_hd import resolve_preview_variant
from .proxy import proxy_asset_id
from .routes_media_helpers import (
    NO_STORE_HEADERS,
    download_disposition as _download_disposition,
    fetch_media_assets as _fetch_media_assets,
    if_none_match_matches as _if_none_match_matches,
    resolve_active_media_for_timeline as _resolve_active_media_for_timeline,
    stream_encrypted_asset as _stream_encrypted_asset,
)
from .staging import decrypt_asset_private as _decrypt_asset_private
from .thumb_cache import ThumbLRUCache, detect_image_mime, maybe_transcode_webp
from .thumb_urls import THUMB_CACHE_CONTROL

router = APIRouter(prefix="/api", tags=["media-stream"])




@router.get("/media/{media_id}/stream")
def stream_media(
    media_id: str,
    request: Request,
    quality: str = Query(default="auto", pattern="^(auto|proxy|original)$"),
    user: AuthenticatedUser = Depends(require_user),
) -> Response:
    """Stream the frame-accurate proxy when ready (default), else the original."""
    settings = request.app.state.settings
    row = _fetch_media_assets(settings.db_path, media_id, user.id)
    proxy_aid = proxy_asset_id(row["proxy_relpath"])
    use_proxy = quality != "original" and proxy_aid is not None
    if use_proxy:
        fpath = asset_path(settings.vault_dir, str(proxy_aid))
        if not fpath.exists():
            use_proxy = False
    if use_proxy:
        resp = _stream_encrypted_asset(
            request, fpath, int(row["owner_id"]), str(proxy_aid), "video/mp4",
            extra_headers={"X-VP-Stream-Source": "proxy"},
        )
    else:
        fpath = asset_path(settings.vault_dir, str(row["video_asset_id"]))
        resp = _stream_encrypted_asset(
            request,
            fpath,
            int(row["owner_id"]),
            str(row["video_asset_id"]),
            str(row["mime_type"] or "video/mp4"),
            extra_headers={"X-VP-Stream-Source": "original"},
        )
    return resp




@router.get("/media/{media_id}/download")
def download_media(
    media_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_user),
) -> Response:
    """Download the ORIGINAL decrypted file (never the streaming proxy)."""
    settings = request.app.state.settings
    row = _fetch_media_assets(settings.db_path, media_id, user.id)
    fpath = asset_path(settings.vault_dir, str(row["video_asset_id"]))
    return _stream_encrypted_asset(
        request,
        fpath,
        int(row["owner_id"]),
        str(row["video_asset_id"]),
        "application/octet-stream",
        disposition=_download_disposition(str(row["title"] or ""), str(row["source_name"] or "")),
    )


@router.get("/media/{media_id}/preview")
def stream_preview(
    media_id: str,
    request: Request,
    quality: str = Query(default="sm", pattern="^(sm|hd)$"),
    user: AuthenticatedUser = Depends(require_user),
) -> Response:
    """Moving hover thumbnail. quality=hd serves the 480 short-edge variant when ready.

    While hd (or a legacy item's summary sm) is still being generated, the best
    ready sm variant is returned with X-Preview-Quality: sm, so hover never fails.
    """
    settings = request.app.state.settings
    row = _fetch_media_assets(settings.db_path, media_id, user.id)
    fpath, asset_id, served = resolve_preview_variant(
        settings, request.app.state.master_key, row, media_id, quality
    )
    return _stream_encrypted_asset(
        request,
        fpath,
        int(row["owner_id"]),
        asset_id,
        "video/mp4",
        extra_headers={"X-Preview-Quality": served},
    )






@router.get("/media/{media_id}/thumb")
def get_thumb(
    media_id: str,
    request: Request,
    v: Optional[str] = Query(default=None, max_length=80),
    r: Optional[str] = Query(default=None, max_length=80),
    user: AuthenticatedUser = Depends(require_user),
) -> Response:
    """Legacy unscoped thumbnail URL. Never stored by the browser."""
    return _thumb_response(media_id, request, user, v if v is not None else r, scoped=False)


@router.get("/media/{media_id}/thumb/account/{account_id}")
@router.get("/media/{media_id}/thumb/account/{account_id}/{version}")
def get_account_thumb(
    media_id: str,
    account_id: int,
    request: Request,
    version: Optional[str] = None,
    user: AuthenticatedUser = Depends(require_user),
) -> Response:
    """Thumbnail URL bound to one account and one thumbnail version."""
    if account_id != int(user.id):
        raise HTTPException(status_code=404, detail="미디어를 찾을 수 없습니다.")
    return _thumb_response(media_id, request, user, version, scoped=version is not None)


def _thumb_response(
    media_id: str,
    request: Request,
    user: AuthenticatedUser,
    ver: Optional[str],
    *,
    scoped: bool,
) -> Response:
    """Decrypted poster with owner-verified LRU cache and optional WebP transcoding.

    Only account-scoped URLs naming the current thumbnail are browser-cacheable.
    Always verifies DB ownership before cache reads.
    """
    import hashlib

    settings = request.app.state.settings
    row = _fetch_media_assets(settings.db_path, media_id, user.id)
    owner_id = int(row["owner_id"])
    thumb_aid = str(row["thumb_asset_id"])
    accept = request.headers.get("accept", "").lower()
    wants_webp = "image/webp" in accept
    fmt = "webp" if wants_webp else "orig"
    etag_suffix = "w" if wants_webp else "j"

    etag = '"' + hashlib.sha256(f"{media_id}:{thumb_aid}:{etag_suffix}".encode()).hexdigest()[:32] + '"'
    # v1.7.2: the browser may cache account-scoped, current-version thumbnails only.
    # Logout and login clear the browser cache so another account cannot reuse them.
    cache = THUMB_CACHE_CONTROL if scoped and ver == thumb_aid else "private, no-store"
    cache_headers = {"Cache-Control": cache, "ETag": etag, "Vary": "Cookie, Accept"}
    inm = request.headers.get("if-none-match", "")
    if inm and _if_none_match_matches(inm, etag):
        return Response(status_code=304, headers=cache_headers)

    tcache: Optional[ThumbLRUCache] = getattr(request.app.state, "thumb_cache", None)
    if tcache is not None:
        cached = tcache.get(owner_id, thumb_aid, fmt)
        if cached is not None:
            return Response(content=cached[0], media_type=cached[1], headers=cache_headers)

    fpath = asset_path(settings.vault_dir, thumb_aid)
    try:
        raw = decrypt_all(
            fpath,
            request.app.state.master_key,
            owner_id,
            thumb_aid,
        )
    except VaultCryptoError as exc:
        raise HTTPException(status_code=404, detail="썸네일을 복호화할 수 없습니다.") from exc

    src_mime = detect_image_mime(raw)
    if wants_webp:
        out_bytes, out_mime = maybe_transcode_webp(raw, src_mime)
    else:
        out_bytes, out_mime = raw, src_mime

    if tcache is not None:
        tcache.put(owner_id, thumb_aid, fmt, out_bytes, out_mime)

    return Response(content=out_bytes, media_type=out_mime, headers=cache_headers)






@router.get("/media/{media_id}/filmstrip")
@router.get("/v1/media/{media_id}/filmstrip")
def get_media_filmstrip(
    media_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_user),
) -> Response:
    settings, master_key, row, enc_path = _resolve_active_media_for_timeline(request, user, media_id)
    mime = str(row["mime_type"] or "")
    if not mime.startswith("video/"):
        raise HTTPException(status_code=400, detail="필름스트립은 영상 미디어만 지원합니다.")
    try:
        p_aid = proxy_asset_id(row["proxy_relpath"])
        p_enc = asset_path(settings.vault_dir, p_aid) if p_aid else None
        data, frames, tile_w, tile_h = get_or_build_filmstrip(
            vault_dir=settings.vault_dir,
            owner_id=user.id,
            media_id=str(row["id"]),
            enc_path=enc_path,
            asset_id=str(row["video_asset_id"]),
            master_key=master_key,
            duration_sec=float(row["duration_sec"] or 0.0),
            tmp_base=settings.tmp_dir,
            proxy_enc_path=p_enc,
            proxy_asset_id=p_aid,
                db_path=settings.db_path,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail="필름스트립을 생성할 수 없습니다.") from exc
    return Response(
        content=data,
        media_type="image/jpeg",
        headers={
            "Cache-Control": "private, no-store",
            "X-Filmstrip-Frames": str(frames),
            "X-Filmstrip-Width": str(tile_w),
            "X-Filmstrip-Height": str(tile_h),
        },
    )


@router.get("/media/{media_id}/waveform")
@router.get("/v1/media/{media_id}/waveform")
def get_media_waveform(
    media_id: str,
    request: Request,
    buckets: int = Query(default=200, ge=32, le=400),
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    settings, master_key, row, enc_path = _resolve_active_media_for_timeline(request, user, media_id)
    mime = str(row["mime_type"] or "")
    if not (mime.startswith("audio/") or mime.startswith("video/")):
        raise HTTPException(status_code=400, detail="파형은 오디오 또는 영상 미디어만 지원합니다.")
    try:
        return get_or_build_waveform(
            vault_dir=settings.vault_dir,
            owner_id=user.id,
            media_id=str(row["id"]),
            enc_path=enc_path,
            asset_id=str(row["video_asset_id"]),
            master_key=master_key,
            duration_sec=float(row["duration_sec"] or 0.0),
            buckets=buckets,
            tmp_base=settings.tmp_dir,
                db_path=settings.db_path,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail="오디오 파형을 생성할 수 없습니다.") from exc


@router.get("/media/{media_id}/keyframes")
@router.get("/v1/media/{media_id}/keyframes")
def get_media_keyframes(
    media_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    settings, master_key, row, enc_path = _resolve_active_media_for_timeline(request, user, media_id)
    mime = str(row["mime_type"] or "")
    if not mime.startswith("video/"):
        raise HTTPException(status_code=400, detail="키프레임 추출은 영상 미디어만 지원합니다.")
    try:
        return get_or_build_keyframes(
            vault_dir=settings.vault_dir,
            owner_id=user.id,
            media_id=str(row["id"]),
            enc_path=enc_path,
            asset_id=str(row["video_asset_id"]),
            master_key=master_key,
            duration_sec=float(row["duration_sec"] or 0.0),
            tmp_base=settings.tmp_dir,
                db_path=settings.db_path,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail="키프레임 정보를 추출할 수 없습니다.") from exc



@router.post("/media/{media_id}/detect-crop")
def detect_media_black_bars(
    media_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    """v1.6.1 C4: Detect letterbox/pillarbox black bars and suggest a normalized crop rect."""
    response.headers.update(NO_STORE_HEADERS)
    settings = request.app.state.settings
    with db_conn(settings.db_path) as conn:
        row = conn.execute(
            "SELECT id, video_asset_id, width, height, duration_sec, mime_type "
            "FROM media_items WHERE id = ? AND owner_id = ? AND deleted_at IS NULL",
            (media_id, user.id),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="미디어를 찾을 수 없습니다.")
    if not str(row["mime_type"] or "").startswith("video/"):
        return {"detected": False, "crop": None}
    # M2: plaintext goes to a private vp-cropdet-* dir (0700, cleaned at startup), never system /tmp.
    import shutil


    work_dir = Path(make_private_tempdir(settings, prefix="vp-cropdet-"))
    tmp_path = work_dir / "src.mp4"
    try:
        fpath = asset_path(settings.vault_dir, row["video_asset_id"])
        _decrypt_asset_private(fpath, tmp_path, request.app.state.master_key, user.id, row["video_asset_id"])
        # M4: share the frame-extraction slot limit with other ffmpeg frame jobs.
        with FRAME_EXTRACT_SLOTS:
            crop = detect_black_bars_crop(
            tmp_path,
            width=int(row["width"] or 0),
            height=int(row["height"] or 0),
            duration_sec=float(row["duration_sec"] or 0.0),
        )
        return {"detected": crop is not None, "crop": crop}
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


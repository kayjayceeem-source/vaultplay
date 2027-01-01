"""Media catalog, Range-decrypted streaming, thumbnails, previews, and progress."""

from __future__ import annotations

import math
import re
import sqlite3
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from .db import db_write_conn
from .auth import AuthenticatedUser, require_user, require_destructive_confirm, utc_now_iso
from .naming import MAX_NAME_LEN, validate_display_name

router = APIRouter(prefix="/api", tags=["media"])
from .db import db_conn  # noqa: F401
from .stores import media_ops_store as store

from .routes_media_helpers import (  # noqa: F401 - public re-exports
    NO_STORE_HEADERS,
    RANGE_RE as _RANGE_RE,
    choose_uniform as _choose_uniform,
    download_disposition as _download_disposition,
    fetch_media_assets as _fetch_media_assets,
    if_none_match_matches as _if_none_match_matches,
    load_clip_vectors as _load_clip_vectors,
    load_collections_map as _load_collections_map,
    load_media_faces_info as _load_media_faces_info,
    load_media_ocr_info as _load_media_ocr_info,
    load_tags_map as _load_tags_map,
    parse_range as _parse_range,
    resolve_active_media_for_timeline as _resolve_active_media_for_timeline,
    serialize_media as _serialize_media,
    set_media_tags as _set_media_tags,
    similar_candidates_sql as _similar_candidates_sql,
    similar_score as _similar_score,
    stream_encrypted_asset as _stream_encrypted_asset,
    strip_weak_etag as _strip_weak_etag,
    title_tokens as _title_tokens,
    similar_duration_bounds,
)


class MediaPatch(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=MAX_NAME_LEN)
    channel: Optional[str] = Field(default=None, max_length=120)
    description: Optional[str] = Field(default=None, max_length=4000)
    favorite: Optional[bool] = None
    tags: Optional[list[str]] = None


class ProgressPut(BaseModel):
    position_sec: float = Field(ge=0.0)
    duration_sec: Optional[float] = Field(default=None, ge=0.0)
    log_history: bool = True

@router.get("/media")
@router.get("/v1/media")
def list_media(
    request: Request,
    response: Response,
    q: Optional[str] = Query(default=None, max_length=120),
    channel: Optional[str] = Query(default=None, max_length=120),
    tag: Optional[str] = Query(default=None, max_length=40),
    collection_id: Optional[str] = Query(default=None, max_length=64),
    favorite: Optional[bool] = Query(default=None),
    aspect: Optional[str] = Query(default=None, max_length=20),
    kinds: Optional[str] = Query(default=None, max_length=40),
    orientations: Optional[str] = Query(default=None, max_length=60),
    qualities: Optional[str] = Query(default=None, max_length=80),
    states: Optional[str] = Query(default=None, max_length=80),
    date_from: Optional[str] = Query(default=None, max_length=20),
    date_to: Optional[str] = Query(default=None, max_length=20),
    tz_offset_min: Optional[int] = Query(default=None, ge=-840, le=840),
    min_duration: Optional[float] = Query(default=None, ge=0, allow_inf_nan=False),
    max_duration: Optional[float] = Query(default=None, ge=0, allow_inf_nan=False),
    min_size_mb: Optional[float] = Query(default=None, ge=0, allow_inf_nan=False),
    max_size_mb: Optional[float] = Query(default=None, ge=0, allow_inf_nan=False),
    camera: Optional[str] = Query(default=None, max_length=100),
    person_ids: Optional[str] = Query(default=None, max_length=512),
    filter: str = Query(default="all"),
    trashed: bool = Query(default=False),
    sort: str = Query(default="newest"),
    paged: bool = Query(default=False),
    limit: Optional[int] = Query(default=None, ge=1, le=500),
    cursor: Optional[str] = Query(default=None, max_length=1024),
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    store.db_conn = db_conn
    return store.list_media(request=request, response=response, q=q, channel=channel, tag=tag, collection_id=collection_id, favorite=favorite, aspect=aspect, kinds=kinds, orientations=orientations, qualities=qualities, states=states, date_from=date_from, date_to=date_to, tz_offset_min=tz_offset_min, min_duration=min_duration, max_duration=max_duration, min_size_mb=min_size_mb, max_size_mb=max_size_mb, camera=camera, person_ids=person_ids, filter=filter, trashed=trashed, sort=sort, paged=paged, limit=limit, cursor=cursor, user=user)



MAX_EXCLUDE_IDS = 100
ASPECT_TOLERANCE = 0.12









@router.get("/media/random-similar")
@router.get("/v1/media/random-similar")
def random_similar_video(
    request: Request,
    response: Response,
    media_id: str = Query(min_length=1, max_length=64),
    exclude_ids: Optional[str] = Query(default=None, max_length=4000),
    collection_id: Optional[str] = Query(default=None, max_length=64),
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    return store.random_similar_video(request=request, response=response, media_id=media_id, exclude_ids=exclude_ids, collection_id=collection_id, user=user)




_GENERIC_CHANNELS = {"", "직접 업로드", "direct upload", "metube", "프레임 캡처", "업로드"}






@router.get("/media/{media_id}/similar")
@router.get("/v1/media/{media_id}/similar")
def list_similar_media(
    media_id: str,
    request: Request,
    response: Response,
    limit: int = Query(default=12, ge=1, le=40),
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    return store.list_similar_media(media_id=media_id, request=request, response=response, limit=limit, user=user)


@router.get("/media/cameras")
@router.get("/v1/media/cameras")
def list_media_cameras(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    return store.list_media_cameras(request=request, response=response, user=user)







@router.get("/media/{media_id}/info")
@router.get("/v1/media/{media_id}/info")
def get_media_info(
    media_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    return store.get_media_info(media_id=media_id, request=request, response=response, user=user)


@router.get("/media/duplicates")
def list_media_duplicates(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    return store.list_media_duplicates(request=request, response=response, user=user)


@router.get("/media/{media_id}")
def get_media(
    media_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    return store.get_media(media_id=media_id, request=request, response=response, user=user)


@router.patch("/media/{media_id}")
def patch_media(
    media_id: str,
    payload: MediaPatch,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    return store.patch_media(media_id=media_id, payload=payload, request=request, response=response, user=user)


@router.delete("/media/{media_id}")
@router.delete("/v1/media/{media_id}")
def delete_media(
    media_id: str,
    request: Request,
    response: Response,
    permanent: bool = Query(default=False),
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    return store.delete_media(media_id=media_id, request=request, response=response, permanent=permanent, user=user)


@router.post("/media/{media_id}/restore")
@router.post("/v1/media/{media_id}/restore")
def restore_media(
    media_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    return store.restore_media(media_id=media_id, request=request, response=response, user=user)


@router.post("/trash/empty")
@router.post("/v1/trash/empty")
def empty_trash(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    return store.empty_trash(request=request, response=response, user=user, write_conn_fn=db_write_conn)


@router.get("/media/{media_id}/progress")
def get_progress(
    media_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    return store.get_progress(media_id=media_id, request=request, response=response, user=user)


@router.put("/media/{media_id}/progress")
def put_progress(
    media_id: str,
    payload: ProgressPut,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    return store.put_progress(media_id=media_id, payload=payload, request=request, response=response, user=user)


@router.get("/history")
def list_history(
    request: Request,
    response: Response,
    limit: int = Query(default=50, ge=1, le=200),
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    return store.list_history(request=request, response=response, limit=limit, user=user)


@router.delete("/history")
def clear_history(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    return store.clear_history(request=request, response=response, user=user)


# ===== v1.3.0 M2C: Timeline Filmstrip, Audio Waveform, and Keyframes Endpoints =====

class BulkMediaIdsRequest(BaseModel):
    media_ids: list[str] = Field(default_factory=list, max_length=500)


@router.post("/media/bulk-trash")
def bulk_trash_media(
    payload: BulkMediaIdsRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    return store.bulk_trash_media(payload=payload, request=request, response=response, user=user)

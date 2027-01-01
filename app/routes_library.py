"""Collections, channels, tags, and ingest queue API routes."""

from __future__ import annotations

import uuid
from collections import Counter
import re
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from .auth import AuthenticatedUser, require_admin, require_user, utc_now_iso
from .ingest import sanitize_ingest_error
from .naming import MAX_NAME_LEN, validate_display_name
from .routes_media_helpers import NO_STORE_HEADERS
from .thumb_urls import media_thumb_url

router = APIRouter(prefix="/api", tags=["library"])
from .stores import library_store as store


class CollectionCreate(BaseModel):
    name: str = Field(min_length=1, max_length=MAX_NAME_LEN)
    description: str = Field(default="", max_length=600)


class CollectionPatch(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=MAX_NAME_LEN)
    description: Optional[str] = Field(default=None, max_length=600)


class CollectionItemPayload(BaseModel):
    media_id: str = Field(min_length=1, max_length=64)
    position: Optional[int] = Field(default=None, ge=0)


@router.get("/collections")
def list_collections(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    return store.list_collections(request=request, response=response, user=user)


@router.post("/collections", status_code=201)
def create_collection(
    payload: CollectionCreate,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    return store.create_collection(payload=payload, request=request, response=response, user=user)


@router.patch("/collections/{collection_id}")
def patch_collection(
    collection_id: str,
    payload: CollectionPatch,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    return store.patch_collection(collection_id=collection_id, payload=payload, request=request, response=response, user=user)


@router.delete("/collections/{collection_id}")
def delete_collection(
    collection_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    return store.delete_collection(collection_id=collection_id, request=request, response=response, user=user)


@router.post("/collections/{collection_id}/items")
def add_collection_item(
    collection_id: str,
    payload: CollectionItemPayload,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    return store.add_collection_item(collection_id=collection_id, payload=payload, request=request, response=response, user=user)


@router.delete("/collections/{collection_id}/items")
def remove_collection_item(
    collection_id: str,
    request: Request,
    response: Response,
    media_id: str = Query(min_length=1, max_length=64),
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    return store.remove_collection_item(collection_id=collection_id, request=request, response=response, media_id=media_id, user=user)


@router.get("/channels")
def list_channels(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    return store.list_channels(request=request, response=response, user=user)


_HASHTAG_RE = re.compile(r"#([0-9A-Za-z_\uAC00-\uD7A3\u3131-\u318E]{2,32})")
_WORD_RE = re.compile(r"[0-9A-Za-z\uAC00-\uD7A3]{2,24}")
_KEYWORD_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "this", "that", "your", "you", "are",
    "was", "were", "have", "has", "not", "but", "all", "can", "out", "new",
    "how", "why", "what", "when", "who", "into", "over", "just", "more",
    "mp4", "webm", "mkv", "mov", "avi", "m4v", "video", "clip", "full",
    "official", "hd", "4k", "1080p", "720p", "2024", "2025", "2026",
    "영상", "동영상", "편집", "사본", "원본", "클립", "전체", "최신",
})


@router.get("/keywords")
def list_keywords(
    request: Request,
    response: Response,
    limit: int = Query(default=24, ge=1, le=60),
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    return store.list_keywords(request=request, response=response, limit=limit, user=user)


@router.get("/tags")
def list_tags(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    return store.list_tags(request=request, response=response, user=user)


@router.get("/ingest/jobs")
def list_ingest_jobs(
    request: Request,
    response: Response,
    limit: int = Query(default=50, ge=1, le=200),
    user: AuthenticatedUser = Depends(require_admin),
) -> dict:
    return store.list_ingest_jobs(request=request, response=response, limit=limit, user=user)


@router.post("/ingest/scan")
def trigger_ingest_scan(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_admin),
) -> dict:
    return store.trigger_ingest_scan(request=request, response=response, user=user)


@router.post("/ingest/jobs/{job_id}/retry")
def retry_ingest_job(
    job_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_admin),
) -> dict:
    return store.retry_ingest_job(job_id=job_id, request=request, response=response, user=user)


class BulkCollectionItemsPayload(BaseModel):
    media_ids: list[str] = Field(default_factory=list, max_length=500)


@router.post("/collections/{collection_id}/items/bulk")
def add_collection_items_bulk(
    collection_id: str,
    payload: BulkCollectionItemsPayload,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    return store.add_collection_items_bulk(collection_id=collection_id, payload=payload, request=request, response=response, user=user)

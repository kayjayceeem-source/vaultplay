"""People & Faces management routes (clean-room Immich v4.0.1 UX + strict multi-user isolation)."""

from __future__ import annotations
from .ram_cache import READ_CACHE
from .stores.people_store import fetch_people_list_rows

import hashlib
import uuid
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from .ai_search import get_ai_settings
from .auth import AuthenticatedUser, require_user, require_destructive_confirm, utc_now_iso
from .routes_media_helpers import NO_STORE_HEADERS
from .thumb_urls import THUMB_CACHE_CONTROL
from .people_counts import has_dirty_people_counts, refresh_people_list_counts
from .face_engine import (
    PeopleMergeError,
    cleanup_orphan_people,
    find_merge_suggestions,
    merge_people,
    read_encrypted_face_crop,
)

router = APIRouter(prefix="/api", tags=["people"])
from .stores import people_ops_store as store


class PersonPatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, max_length=120)
    is_hidden: bool | None = None
    is_favorite: bool | None = None
    cover_face_id: str | None = Field(default=None, max_length=64)
    birthday: str | None = Field(default=None, max_length=32)


class PeopleMergeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_id: str = Field(..., min_length=1, max_length=64)
    source_ids: list[str] = Field(..., min_length=1, max_length=20)


class FacePatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    person_id: str | None = Field(default=None, max_length=64)
    new_person_name: str | None = Field(default=None, max_length=120)
    detach: bool = False


@router.get("/people")
@router.get("/v1/people")
def list_people(
    request: Request,
    response: Response,
    include_hidden: bool = Query(default=False),
    include_all: bool = Query(default=False),
    limit: Optional[int] = Query(default=None, ge=1, le=2000),
    offset: int = Query(default=0, ge=0),
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    return store.list_people(request=request, response=response, include_hidden=include_hidden, include_all=include_all, limit=limit, offset=offset, user=user)


@router.get("/people/{person_id}")
@router.get("/v1/people/{person_id}")
def get_person_detail(
    person_id: str,
    request: Request,
    response: Response,
    limit: int = Query(default=60, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=10000),
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    return store.get_person_detail(person_id=person_id, request=request, response=response, limit=limit, offset=offset, user=user)


@router.patch("/people/{person_id}")
@router.patch("/v1/people/{person_id}")
def patch_person(
    person_id: str,
    payload: PersonPatchRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    return store.patch_person(person_id=person_id, payload=payload, request=request, response=response, user=user)


@router.post("/people/merge")
@router.post("/v1/people/merge")
def post_merge_people(
    payload: PeopleMergeRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    return store.post_merge_people(payload=payload, request=request, response=response, user=user)


@router.delete("/people/{person_id}")
@router.delete("/v1/people/{person_id}")
def delete_person(
    person_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    return store.delete_person(person_id=person_id, request=request, response=response, user=user)


@router.get("/people/{person_id}/thumbnail")
@router.get("/v1/people/{person_id}/thumbnail")
def get_person_thumbnail(
    person_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_user),
) -> Response:
    return store.get_person_thumbnail(person_id=person_id, request=request, user=user)


@router.get("/faces/{face_id}/thumbnail")
@router.get("/v1/faces/{face_id}/thumbnail")
def get_face_thumbnail(
    face_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_user),
) -> Response:
    return store.get_face_thumbnail(face_id=face_id, request=request, user=user)


@router.get("/people/{person_id}/thumbnail/account/{account_id}")
@router.get("/v1/people/{person_id}/thumbnail/account/{account_id}")
def get_account_person_thumbnail(
    person_id: str,
    account_id: int,
    request: Request,
    user: AuthenticatedUser = Depends(require_user),
) -> Response:
    return store.get_account_person_thumbnail(person_id=person_id, account_id=account_id, request=request, user=user)


@router.get("/faces/{face_id}/thumbnail/account/{account_id}")
@router.get("/v1/faces/{face_id}/thumbnail/account/{account_id}")
@router.get("/faces/{face_id}/thumbnail/account/{account_id}/{version}")
@router.get("/v1/faces/{face_id}/thumbnail/account/{account_id}/{version}")
def get_account_face_thumbnail(
    face_id: str,
    account_id: int,
    request: Request,
    version: Optional[str] = None,
    user: AuthenticatedUser = Depends(require_user),
) -> Response:
    return store.get_account_face_thumbnail(face_id=face_id, account_id=account_id, request=request, version=version, user=user)


@router.patch("/faces/{face_id}")
@router.patch("/v1/faces/{face_id}")
def patch_face(
    face_id: str,
    payload: FacePatchRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    return store.patch_face(face_id=face_id, payload=payload, request=request, response=response, user=user)


@router.post("/media/{media_id}/faces/detect")
@router.post("/v1/media/{media_id}/faces/detect")
def detect_media_faces(
    media_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    return store.detect_media_faces(media_id=media_id, request=request, response=response, user=user)

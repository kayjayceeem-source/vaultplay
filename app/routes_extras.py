"""Encrypted video comments, single-frame extraction, and contact sheet routes.

100% encrypted at rest:
- Comments are stored in SQLite strictly as AES-256-GCM ciphertext (body_ct, body_nonce)
  with AAD bound to (owner_id, media_id, comment_id).
- Extracted PNG frames and contact sheets are encrypted on disk as LFMEv2 assets
  under vault_dir, with private 0700 temp dirs always removed in finally.
"""

from __future__ import annotations
from .ai_search import notify_ai_media_changed  # lazy: ai_search imports ingest
from .ffmpeg_bin import ffmpeg_bin

import json
import math
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from .auth import AuthenticatedUser, require_user, utc_now_iso
from .config import make_private_tempdir
from .editor_ffmpeg import FRAME_EXTRACT_SLOTS
from .crypto import (
    VaultCryptoError,
    decrypt_all,
    decrypt_range,
    decrypt_text_field,
    encrypt_file,
    encrypt_text_field,
    read_header,
)
from .ingest import asset_path, av1_input_decoder_args
from .naming import build_content_disposition
from .quotas import serialized_quota_write
from .routes_media_helpers import serialize_media as _serialize_media
from .routes_media_helpers import NO_STORE_HEADERS

router = APIRouter(tags=["extras"])
from .stores import extras_store as store


class CommentCreate(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    body: str = Field(min_length=1, max_length=4000)
    at_sec: Optional[float] = Field(default=None, ge=0.0, allow_inf_nan=False)


class CommentPatch(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    body: str = Field(min_length=1, max_length=4000)
    at_sec: Optional[float] = Field(default=None, ge=0.0, allow_inf_nan=False)


class FrameExtractRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    at_sec: float = Field(ge=0.0, allow_inf_nan=False)


class ContactSheetRequest(BaseModel):
    count: int = Field(default=12, ge=4, le=24)


# ==================== Encrypted Video Comments ====================


@router.get("/api/videos/{media_id}/comments")
@router.get("/api/v1/media/{media_id}/comments")
def list_comments(
    media_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    return store.list_comments(media_id=media_id, request=request, response=response, user=user)


@router.post("/api/videos/{media_id}/comments", status_code=201)
@router.post("/api/v1/media/{media_id}/comments", status_code=201)
def create_comment(
    media_id: str,
    payload: CommentCreate,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    return store.create_comment(media_id=media_id, payload=payload, request=request, response=response, user=user)


@router.patch("/api/videos/{media_id}/comments/{comment_id}")
@router.patch("/api/v1/media/{media_id}/comments/{comment_id}")
def update_comment(
    media_id: str,
    comment_id: str,
    payload: CommentPatch,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    return store.update_comment(media_id=media_id, comment_id=comment_id, payload=payload, request=request, response=response, user=user)


@router.delete("/api/videos/{media_id}/comments/{comment_id}")
@router.delete("/api/v1/media/{media_id}/comments/{comment_id}")
def delete_comment(
    media_id: str,
    comment_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    return store.delete_comment(media_id=media_id, comment_id=comment_id, request=request, response=response, user=user)


# ==================== Encrypted Frame Extraction & Contact Sheet ====================


@router.get("/api/videos/{media_id}/frames")
@router.get("/api/v1/media/{media_id}/frames")
def list_frames(
    media_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    return store.list_frames(media_id=media_id, request=request, response=response, user=user)


@router.post("/api/videos/{media_id}/frames/extract", status_code=201)
@router.post("/api/v1/media/{media_id}/frames/extract", status_code=201)
def extract_single_frame(
    media_id: str,
    payload: FrameExtractRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    return store.extract_single_frame(media_id=media_id, payload=payload, request=request, response=response, user=user)


@router.post("/api/videos/{media_id}/frames/contact-sheet", status_code=201)
@router.post("/api/v1/media/{media_id}/frames/contact-sheet", status_code=201)
def create_contact_sheet(
    media_id: str,
    payload: ContactSheetRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    return store.create_contact_sheet(media_id=media_id, payload=payload, request=request, response=response, user=user)


@router.get("/api/videos/{media_id}/frames/{frame_id}/image")
@router.get("/api/v1/media/{media_id}/frames/{frame_id}/image")
def get_frame_image(
    media_id: str,
    frame_id: str,
    request: Request,
    download: bool = Query(default=False),
    user: AuthenticatedUser = Depends(require_user),
) -> Response:
    return store.get_frame_image(media_id=media_id, frame_id=frame_id, request=request, download=download, user=user)


@router.delete("/api/videos/{media_id}/frames/{frame_id}")
@router.delete("/api/v1/media/{media_id}/frames/{frame_id}")
def delete_frame(
    media_id: str,
    frame_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    return store.delete_frame(media_id=media_id, frame_id=frame_id, request=request, response=response, user=user)



@router.post("/api/videos/frames/{frame_id}/promote")
@router.post("/api/v1/frames/{frame_id}/promote")
def promote_frame_to_library(
    frame_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    return store.promote_frame_to_library(frame_id=frame_id, request=request, response=response, user=user)


@router.get("/api/frames")
@router.get("/api/v1/frames")
def list_all_frames(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    return store.list_all_frames(request=request, response=response, user=user)

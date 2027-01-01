"""Hybrid AI Search, Smart OCR, and Immich-style AI Settings routes (KeepPlay v1.3.0 M2B)."""

from __future__ import annotations
from .stores import ai_ops_store as store
from .adaptive_controller import CONTROLLER

import math
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, field_validator

from .ai_search import OcrDisabledError, get_ai_settings, save_ai_settings
from .auth import AuthenticatedUser, require_user, require_destructive_confirm
from .routes_media_helpers import NO_STORE_HEADERS
from .face_engine import cluster_owner_faces

router = APIRouter(prefix="/api", tags=["ai"])


class AiSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=False)

    face_min_score: float | None = None
    face_max_distance: float | None = None
    face_min_faces: int | None = None
    face_min_area_ratio: float | None = None
    ocr_mode: Literal["smart", "off", "all"] | None = None
    ocr_min_detection_score: float | None = None
    ocr_min_recognition_score: float | None = None
    ocr_max_resolution: int | None = None
    duplicate_max_distance: float | None = None
    idle_unload_seconds: int | None = None

    @field_validator("face_min_score", mode="before")
    @classmethod
    def _v_face_min_score(cls, v: Any) -> Any:
        return None if v is None else store.check_finite_float(v, 0.1, 1.0)

    @field_validator("face_max_distance", mode="before")
    @classmethod
    def _v_face_max_distance(cls, v: Any) -> Any:
        return None if v is None else store.check_finite_float(v, 0.1, 2.0)

    @field_validator("face_min_faces", mode="before")
    @classmethod
    def _v_face_min_faces(cls, v: Any) -> Any:
        return None if v is None else store.check_int_range(v, 1, 20)

    @field_validator("face_min_area_ratio", mode="before")
    @classmethod
    def _v_face_min_area_ratio(cls, v: Any) -> Any:
        return None if v is None else store.check_finite_float(v, 0.0005, 0.25)

    @field_validator("ocr_min_detection_score", mode="before")
    @classmethod
    def _v_ocr_det(cls, v: Any) -> Any:
        return None if v is None else store.check_finite_float(v, 0.1, 1.0)

    @field_validator("ocr_min_recognition_score", mode="before")
    @classmethod
    def _v_ocr_rec(cls, v: Any) -> Any:
        return None if v is None else store.check_finite_float(v, 0.1, 1.0)

    @field_validator("ocr_max_resolution", mode="before")
    @classmethod
    def _v_ocr_res(cls, v: Any) -> Any:
        return None if v is None else store.check_int_range(v, 256, 2048)

    @field_validator("duplicate_max_distance", mode="before")
    @classmethod
    def _v_dup_dist(cls, v: Any) -> Any:
        return None if v is None else store.check_finite_float(v, 0.001, 0.1)

    @field_validator("idle_unload_seconds", mode="before")
    @classmethod
    def _v_idle(cls, v: Any) -> Any:
        return None if v is None else store.check_int_range(v, 30, 3600)


class ReclusterRequest(BaseModel):
    reset: bool = False


@router.get("/search/hybrid")
@router.get("/v1/search/hybrid")
def search_hybrid(
    request: Request,
    response: Response,
    q: str = Query(default="", max_length=256),
    person_ids: str = Query(default="", max_length=512),
    similar_to: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=40, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=10000),
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    return store.search_hybrid(request=request, response=response, q=q, person_ids=person_ids, similar_to=similar_to, limit=limit, offset=offset, user=user)


@router.post("/media/{media_id}/ocr")
@router.post("/v1/media/{media_id}/ocr")
def trigger_media_ocr(
    media_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    return store.trigger_media_ocr(media_id=media_id, request=request, response=response, user=user)


@router.get("/ai/settings")
@router.get("/v1/ai/settings")
def get_user_ai_settings(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    return store.get_user_ai_settings(request=request, response=response, user=user)


@router.put("/ai/settings")
@router.put("/v1/ai/settings")
def put_user_ai_settings(
    payload: AiSettingsUpdate,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    return store.put_user_ai_settings(payload=payload, request=request, response=response, user=user)


@router.get("/ai/status")
@router.get("/v1/ai/status")
def get_ai_status(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    return store.get_ai_status(request=request, response=response, user=user)


@router.post("/ai/scan-missing")
@router.post("/v1/ai/scan-missing")
def scan_missing_ai(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    return store.scan_missing_ai(request=request, response=response, user=user)


@router.post("/ai/recluster")
@router.post("/v1/ai/recluster")
def recluster_faces(
    request: Request,
    response: Response,
    payload: ReclusterRequest | None = None,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    return store.recluster_faces(request=request, response=response, payload=payload, user=user)


@router.post("/ai/faces/reset")
@router.post("/v1/ai/faces/reset")
def reset_user_faces(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    return store.reset_user_faces(request=request, response=response, user=user)

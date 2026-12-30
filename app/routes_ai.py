"""Hybrid AI Search, Smart OCR, and Immich-style AI Settings routes (KeepPlay v1.3.0 M2B)."""

from __future__ import annotations

import math
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .ai_search import OcrDisabledError, get_ai_settings, save_ai_settings
from .auth import AuthenticatedUser, require_user, require_destructive_confirm
from .routes_media import NO_STORE_HEADERS
from .face_engine import cluster_owner_faces

router = APIRouter(prefix="/api", tags=["ai"])


def _require_unlocked(request: Request) -> Any:
    if getattr(request.app.state, "vault_locked", False) or getattr(request.app.state, "master_key", None) is None:
        raise HTTPException(status_code=503, detail="Vault is locked")
    engine = getattr(request.app.state, "ai_engine", None)
    if engine is None or engine.master_key is None:
        raise HTTPException(status_code=503, detail="Vault is locked")
    return engine


def _check_finite_float(v: Any, lo: float, hi: float) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError("유효한 숫자를 입력해 주세요.")
    fv = float(v)
    if not math.isfinite(fv) or fv < lo or fv > hi:
        raise ValueError(f"허용 범위는 {lo} ~ {hi}입니다.")
    return fv


def _check_int_range(v: Any, lo: int, hi: int) -> int:
    if isinstance(v, bool) or not isinstance(v, int):
        raise ValueError("정수를 입력해 주세요.")
    if v < lo or v > hi:
        raise ValueError(f"허용 범위는 {lo} ~ {hi}입니다.")
    return int(v)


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
        return None if v is None else _check_finite_float(v, 0.1, 1.0)

    @field_validator("face_max_distance", mode="before")
    @classmethod
    def _v_face_max_distance(cls, v: Any) -> Any:
        return None if v is None else _check_finite_float(v, 0.1, 2.0)

    @field_validator("face_min_faces", mode="before")
    @classmethod
    def _v_face_min_faces(cls, v: Any) -> Any:
        return None if v is None else _check_int_range(v, 1, 20)

    @field_validator("face_min_area_ratio", mode="before")
    @classmethod
    def _v_face_min_area_ratio(cls, v: Any) -> Any:
        return None if v is None else _check_finite_float(v, 0.0005, 0.25)

    @field_validator("ocr_min_detection_score", mode="before")
    @classmethod
    def _v_ocr_det(cls, v: Any) -> Any:
        return None if v is None else _check_finite_float(v, 0.1, 1.0)

    @field_validator("ocr_min_recognition_score", mode="before")
    @classmethod
    def _v_ocr_rec(cls, v: Any) -> Any:
        return None if v is None else _check_finite_float(v, 0.1, 1.0)

    @field_validator("ocr_max_resolution", mode="before")
    @classmethod
    def _v_ocr_res(cls, v: Any) -> Any:
        return None if v is None else _check_int_range(v, 256, 2048)

    @field_validator("duplicate_max_distance", mode="before")
    @classmethod
    def _v_dup_dist(cls, v: Any) -> Any:
        return None if v is None else _check_finite_float(v, 0.001, 0.1)

    @field_validator("idle_unload_seconds", mode="before")
    @classmethod
    def _v_idle(cls, v: Any) -> Any:
        return None if v is None else _check_int_range(v, 30, 3600)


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
    engine = _require_unlocked(request)
    pids = [p.strip() for p in person_ids.split(",") if p.strip()]
    sem = getattr(request.app.state, "semantic_service", None)
    res = engine.hybrid_search(
        user.id,
        query=q,
        person_ids=pids,
        similar_to=similar_to,
        limit=limit,
        offset=offset,
        semantic_service=sem,
    )
    response.headers.update(NO_STORE_HEADERS)
    return res


@router.post("/media/{media_id}/ocr")
@router.post("/v1/media/{media_id}/ocr")
def trigger_media_ocr(
    media_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    """On-demand Smart OCR for any photo or video (bypasses 'smart' video skip)."""
    engine = _require_unlocked(request)
    try:
        res = engine.run_ocr_for_media(user.id, media_id, force=True)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except OcrDisabledError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    response.headers.update(NO_STORE_HEADERS)
    return res


@router.get("/ai/settings")
@router.get("/v1/ai/settings")
def get_user_ai_settings(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    _require_unlocked(request)
    cfg = get_ai_settings(request.app.state.settings.db_path, user.id)
    response.headers.update(NO_STORE_HEADERS)
    return cfg


@router.put("/ai/settings")
@router.put("/v1/ai/settings")
def put_user_ai_settings(
    payload: AiSettingsUpdate,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    _require_unlocked(request)
    updates = {k: v for k, v in payload.model_dump().items() if v is not None}
    saved = save_ai_settings(request.app.state.settings.db_path, user.id, updates)
    # Settings event: re-enabling Smart OCR (or changing face thresholds) drains
    # items that were skipped while the feature was off.
    engine = getattr(request.app.state, "ai_engine", None)
    if engine is not None:
        # Face scanning stays on even when OCR is off, so always re-check this owner.
        engine.notify_owner(user.id)
    response.headers.update(NO_STORE_HEADERS)
    return saved


@router.get("/ai/status")
@router.get("/v1/ai/status")
def get_ai_status(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    engine = _require_unlocked(request)
    status = engine.get_status(user.id)
    from .adaptive_controller import CONTROLLER

    status["adaptive_concurrency"] = CONTROLLER.status()
    response.headers.update(NO_STORE_HEADERS)
    return status


@router.post("/ai/scan-missing")
@router.post("/v1/ai/scan-missing")
def scan_missing_ai(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    engine = _require_unlocked(request)
    res = engine.scan_missing_for_owner(user.id, max_items=50)
    response.headers.update(NO_STORE_HEADERS)
    # v1.3.1: tell the UI when optional face/OCR engines are missing instead of a silent "0개".
    return {"ok": True, **res, **engine.engine_availability()}


@router.post("/ai/recluster")
@router.post("/v1/ai/recluster")
def recluster_faces(
    request: Request,
    response: Response,
    payload: ReclusterRequest | None = None,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    _require_unlocked(request)
    db_path = request.app.state.settings.db_path
    ai_cfg = get_ai_settings(db_path, user.id)
    reset = bool(payload.reset) if payload is not None else False
    res = cluster_owner_faces(
        db_path,
        user.id,
        min_score=float(ai_cfg["face_min_score"]),
        max_distance=float(ai_cfg["face_max_distance"]),
        min_faces=int(ai_cfg["face_min_faces"]),
        reset_unmanual=reset,
    )
    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True, **res}


@router.post("/ai/faces/reset")
@router.post("/v1/ai/faces/reset")
def reset_user_faces(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    """Strictly per-user face/people reset + immediate background rescan."""
    engine = _require_unlocked(request)
    require_destructive_confirm(request)
    res = engine.reset_owner_faces(user.id)
    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True, **res}

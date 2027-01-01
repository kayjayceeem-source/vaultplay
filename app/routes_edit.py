"""Non-blocking video editing, poster frame extraction, and SSE progress routes."""

from __future__ import annotations

import asyncio
import json
import shutil
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from starlette.background import BackgroundTask

from .audio_extract import (
    AudioExtractQueueFull,
    NoAudioTrackError,
    extract_audio_download,
    extract_audio_save,
)
from .auth import AuthenticatedUser, require_user
from .db import db_conn
from .naming import build_content_disposition
from .quotas import enforce_user_quota
from .editor import FRAME_EXTRACT_SLOTS, EditQueueFull, extract_and_replace_poster
from .photo_edit import PHOTO_EDIT_SLOTS, ImageTooLargeError, edit_photo
from .color_blur import ColorGradePayload, TimedBlurRegion, MAX_TIMED_BLUR_REGIONS
from .routes_media_helpers import NO_STORE_HEADERS

router = APIRouter(tags=["edit"])


def _reject_bool(value: Any) -> Any:
    """Booleans are ints in Python, so pydantic would coerce true -> 1.0."""
    if isinstance(value, bool):
        raise ValueError("불리언 값은 숫자 편집 값으로 사용할 수 없습니다.")
    return value


class CropPayload(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    x: float = Field(ge=0.0, lt=1.0, allow_inf_nan=False)
    y: float = Field(ge=0.0, lt=1.0, allow_inf_nan=False)
    w: float = Field(ge=0.05, le=1.0, allow_inf_nan=False)
    h: float = Field(ge=0.05, le=1.0, allow_inf_nan=False)

    @field_validator("x", "y", "w", "h", mode="before")
    @classmethod
    def _no_bool(cls, v: Any) -> Any:
        return _reject_bool(v)


class KeepSegmentPayload(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    start: float = Field(ge=0.0, le=36000.0, allow_inf_nan=False)
    end: float = Field(gt=0.0, le=36000.0, allow_inf_nan=False)

    @field_validator("start", "end", mode="before")
    @classmethod
    def _no_bool(cls, v: Any) -> Any:
        return _reject_bool(v)

    @model_validator(mode="after")
    def _check_order(self) -> "KeepSegmentPayload":
        if self.end <= self.start:
            raise ValueError("구간 끝 시간은 시작 시간보다 커야 합니다.")
        return self


class EditJobRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    rotate: int = Field(default=0)
    trim_start: Optional[float] = Field(default=None, ge=0.0, allow_inf_nan=False)
    trim_end: Optional[float] = Field(default=None, ge=0.0, allow_inf_nan=False)
    trim_mode: str = Field(default="accurate")
    flip_h: bool = False
    flip_v: bool = False
    crop: Optional[CropPayload] = None
    mute: bool = False
    save_mode: str = Field(default="copy")
    title: Optional[str] = Field(default=None, max_length=240)
    quality: Literal["original", "high", "balanced"] = "original"
    segments: Optional[list[KeepSegmentPayload]] = Field(default=None, max_length=50)
    keyframe_snap: bool = False
    color: Optional[ColorGradePayload] = None
    timed_blurs: list[TimedBlurRegion] = Field(default_factory=list, max_length=MAX_TIMED_BLUR_REGIONS)


class PosterRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    at_sec: float = Field(ge=0.0, allow_inf_nan=False)


@router.post("/api/v1/media/{media_id}/edit", status_code=202)
@router.post("/api/media/{media_id}/edit", status_code=202)
def create_edit_job(
    media_id: str,
    payload: EditJobRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    if payload.save_mode == "copy":
        with db_conn(request.app.state.settings.db_path) as con:
            enforce_user_quota(con, user.id, 0)
    worker = request.app.state.edit_worker
    try:
        job = worker.submit_job(user.id, media_id, payload.model_dump())
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except EditQueueFull as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    response.headers.update(NO_STORE_HEADERS)
    return job


@router.post("/api/v1/media/{media_id}/poster")
@router.post("/api/media/{media_id}/poster")
def set_poster_frame(
    media_id: str,
    payload: PosterRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    try:
        # L1: share the 2-slot extraction limit with frame/contact-sheet routes.
        with FRAME_EXTRACT_SLOTS:
            result = extract_and_replace_poster(
                settings=request.app.state.settings,
                master_key=request.app.state.master_key,
                owner_id=user.id,
                media_id=media_id,
                at_sec=payload.at_sec,
                thumb_cache=getattr(request.app.state, "thumb_cache", None),
            )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail="대표 썸네일을 추출하지 못했습니다.") from exc
    response.headers.update(NO_STORE_HEADERS)
    return result


@router.get("/api/v1/jobs/edit")
@router.get("/api/jobs/edit")
def list_edit_jobs(
    request: Request,
    response: Response,
    limit: int = Query(default=30, ge=1, le=100),
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    worker = request.app.state.edit_worker
    items = worker.list_jobs(user.id, limit=limit)
    response.headers.update(NO_STORE_HEADERS)
    return {"items": items}


@router.post("/api/v1/jobs/edit/{job_id}/cancel")
@router.post("/api/jobs/edit/{job_id}/cancel")
def cancel_edit_job(
    job_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    worker = request.app.state.edit_worker
    try:
        job = worker.cancel_job(user.id, job_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    response.headers.update(NO_STORE_HEADERS)
    return job


@router.get("/api/v1/jobs/edit/stream")
@router.get("/api/jobs/edit/stream")
async def stream_edit_jobs(
    request: Request,
    user: AuthenticatedUser = Depends(require_user),
) -> StreamingResponse:
    """SSE stream for active edit jobs; closes cleanly when all jobs finish."""
    worker = request.app.state.edit_worker
    sub = worker.subscribe(user.id)
    _loop, queue = sub

    async def event_gen():
        try:
            initial = worker.list_jobs(user.id, limit=30)
            yield f"event: snapshot\ndata: {json.dumps({'items': initial}, ensure_ascii=False)}\n\n"
            if not any(j["status"] in ("queued", "running") for j in initial):
                yield "event: idle\ndata: {}\n\n"
                return

            while True:
                if await request.is_disconnected():
                    break
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=15.0)
                except asyncio.TimeoutError:
                    if not worker.has_active_jobs(user.id):
                        yield "event: idle\ndata: {}\n\n"
                        break
                    yield ": keepalive\n\n"
                    continue

                if msg.get("type") == "shutdown":
                    break
                if msg.get("type") == "job":
                    yield f"event: job\ndata: {json.dumps(msg['job'], ensure_ascii=False)}\n\n"
                    if not worker.has_active_jobs(user.id):
                        yield "event: idle\ndata: {}\n\n"
                        break
        finally:
            worker.unsubscribe(user.id, sub)

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            **NO_STORE_HEADERS,
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


class EditRetryConflict(Exception):
    pass


@router.post("/api/edit/jobs/{job_id}/retry", status_code=202)
@router.post("/api/v1/edit/jobs/{job_id}/retry", status_code=202)
@router.post("/api/jobs/edit/{job_id}/retry", status_code=202)
def retry_edit_job(
    job_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    """Re-queue the caller's own failed/canceled edit job (owner-scoped, CSRF-checked)."""
    worker = request.app.state.edit_worker
    try:
        job = worker.retry_job(user.id, job_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except EditQueueFull as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    response.headers.update(NO_STORE_HEADERS)
    return job


class PhotoTiltPayload(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    straighten: float = Field(default=0.0, ge=-45.0, le=45.0, allow_inf_nan=False)
    horizontal: float = Field(default=0.0, ge=-30.0, le=30.0, allow_inf_nan=False)
    vertical: float = Field(default=0.0, ge=-30.0, le=30.0, allow_inf_nan=False)

    @field_validator("straighten", "horizontal", "vertical", mode="before")
    @classmethod
    def _no_bool(cls, v: Any) -> Any:
        return _reject_bool(v)


class BlurStrokePayload(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    points: list[tuple[float, float]] = Field(min_length=1, max_length=1000)
    radius: float = Field(default=0.04, ge=0.002, le=0.25, allow_inf_nan=False)
    strength: float = Field(default=16.0, ge=1.0, le=60.0, allow_inf_nan=False)

    @field_validator("radius", "strength", mode="before")
    @classmethod
    def _no_bool(cls, v: Any) -> Any:
        return _reject_bool(v)

    @field_validator("points", mode="before")
    @classmethod
    def _no_bool_points(cls, v: Any) -> Any:
        if isinstance(v, list):
            for pt in v:
                if isinstance(pt, (list, tuple)) and any(isinstance(c, bool) for c in pt):
                    raise ValueError("블러 좌표에는 불리언을 사용할 수 없습니다.")
        return v


class BlurRectPayload(BaseModel):
    """Axis-aligned source rect (x, y, w, h) or a 4-corner source quad."""

    model_config = ConfigDict(allow_inf_nan=False)

    x: Optional[float] = Field(default=None, ge=0.0, lt=1.0, allow_inf_nan=False)
    y: Optional[float] = Field(default=None, ge=0.0, lt=1.0, allow_inf_nan=False)
    w: Optional[float] = Field(default=None, ge=0.005, le=1.0, allow_inf_nan=False)
    h: Optional[float] = Field(default=None, ge=0.005, le=1.0, allow_inf_nan=False)
    quad: Optional[list[tuple[float, float]]] = Field(default=None, min_length=4, max_length=4)
    strength: float = Field(default=16.0, ge=1.0, le=60.0, allow_inf_nan=False)

    @field_validator("x", "y", "w", "h", "strength", mode="before")
    @classmethod
    def _no_bool(cls, v: Any) -> Any:
        return _reject_bool(v)

    @field_validator("quad", mode="before")
    @classmethod
    def _quad_ok(cls, v: Any) -> Any:
        if isinstance(v, list):
            for pt in v:
                if isinstance(pt, (list, tuple)):
                    if any(isinstance(c, bool) for c in pt):
                        raise ValueError("블러 좌표에는 불리언을 사용할 수 없습니다.")
                    for c in pt:
                        # Info: require real JSON numbers (reject "5", null, nested lists).
                        if not isinstance(c, (int, float)):
                            raise ValueError("블러 사각형 꼭짓점은 숫자여야 합니다.")
                        if not (-0.1 <= float(c) <= 1.1):
                            raise ValueError("블러 사각형 꼭짓점이 범위를 벗어났습니다.")
        return v

    @model_validator(mode="after")
    def _rect_or_quad(self) -> "BlurRectPayload":
        if self.quad is None and None in (self.x, self.y, self.w, self.h):
            raise ValueError("블러 사각형은 x, y, w, h 또는 quad가 필요합니다.")
        return self


class PhotoBlurPayload(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    strokes: list[BlurStrokePayload] = Field(default_factory=list, max_length=200)
    rects: list[BlurRectPayload] = Field(default_factory=list, max_length=100)


class PhotoEditRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    rotate: int = Field(default=0)
    flip_h: bool = False
    flip_v: bool = False
    crop: Optional[CropPayload] = None
    tilt: Optional[PhotoTiltPayload] = None
    blur: Optional[PhotoBlurPayload] = None
    color: Optional[ColorGradePayload] = None
    save_mode: Literal["copy", "overwrite"] = "copy"
    title: Optional[str] = Field(default=None, max_length=240)

    @field_validator("rotate", mode="before")
    @classmethod
    def _no_bool_rotate(cls, v: Any) -> Any:
        return _reject_bool(v)


@router.post("/api/v1/media/{media_id}/edit-photo")
@router.post("/api/media/{media_id}/edit-photo")
def edit_photo_route(
    media_id: str,
    payload: PhotoEditRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    """Synchronously apply EXIF-safe rotate/flip/crop to an encrypted photo."""
    if payload.save_mode == "copy":
        with db_conn(request.app.state.settings.db_path) as con:
            enforce_user_quota(con, user.id, 0)
    try:
        with PHOTO_EDIT_SLOTS:
            item = edit_photo(
                settings=request.app.state.settings,
                master_key=request.app.state.master_key,
                owner_id=user.id,
                media_id=media_id,
                rotate=payload.rotate,
                flip_h=payload.flip_h,
                flip_v=payload.flip_v,
                crop=payload.crop.model_dump() if payload.crop is not None else None,
                tilt=payload.tilt.model_dump() if payload.tilt is not None else None,
                blur=payload.blur.model_dump() if payload.blur is not None else None,
                color=payload.color.model_dump() if payload.color is not None else None,
                save_mode=payload.save_mode,
                title=payload.title,
                thumb_cache=getattr(request.app.state, "thumb_cache", None),
                ai_engine=getattr(request.app.state, "ai_engine", None),
                semantic_service=getattr(request.app.state, "semantic_service", None),
            )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ImageTooLargeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    response.headers.update(NO_STORE_HEADERS)
    return item


class ExtractAudioRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    start_sec: Optional[float] = Field(default=None, ge=0.0)
    end_sec: Optional[float] = Field(default=None, gt=0.0)
    format: Literal["mp3", "m4a"] = "mp3"
    mode: Literal["save", "download"] = "save"
    title: Optional[str] = Field(default=None, max_length=240)


@router.post("/api/v1/media/{media_id}/extract-audio")
@router.post("/api/media/{media_id}/extract-audio")
def extract_audio_route(
    media_id: str,
    payload: ExtractAudioRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> Any:
    """Extract full or trimmed audio (MP3/M4A) from a video or audio item."""
    if payload.mode == "save":
        with db_conn(request.app.state.settings.db_path) as con:
            enforce_user_quota(con, user.id, 0)
        try:
            item = extract_audio_save(
                settings=request.app.state.settings,
                master_key=request.app.state.master_key,
                owner_id=user.id,
                media_id=media_id,
                start_sec=payload.start_sec,
                end_sec=payload.end_sec,
                fmt=payload.format,
                title=payload.title,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except AudioExtractQueueFull as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        except (NoAudioTrackError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        response.headers.update(NO_STORE_HEADERS)
        return item

    try:
        dl = extract_audio_download(
            settings=request.app.state.settings,
            master_key=request.app.state.master_key,
            owner_id=user.id,
            media_id=media_id,
            start_sec=payload.start_sec,
            end_sec=payload.end_sec,
            fmt=payload.format,
            title=payload.title,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AudioExtractQueueFull as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except (NoAudioTrackError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    return FileResponse(
        path=dl.file_path,
        media_type=dl.media_type,
        headers={
            **NO_STORE_HEADERS,
            "Content-Disposition": build_content_disposition(dl.filename),
        },
        background=BackgroundTask(shutil.rmtree, dl.temp_dir, ignore_errors=True),
    )

"""KeepPlay v1.1.0 — Editing Studio API routes."""

from __future__ import annotations
from .ingest import asset_path
from .studio import MAX_CUT_RANGES_PER_CLIP
from .ffmpeg_bin import ffmpeg_bin
from .crypto import decrypt_range, read_header
from .config import make_private_tempdir

import json
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from .color_blur import reject_bool
from .registries.studio_overlays import serialize_overlay_types
from .studio_templates import MAX_TEMPLATE_BYTES, TemplateValidationError, export_studio_template, import_studio_template
from .studio_overlay_assets import (
    MAX_OVERLAY_PNG_BYTES,
    OverlayAssetError,
    delete_user_overlay_png,
    list_user_overlay_pngs,
    read_user_overlay_png_bytes,
    resolve_user_overlay_png,
    save_user_overlay_png,
)
from .studio_render import MAX_STUDIO_DIM, MAX_STUDIO_PIXELS, estimate_studio_export_bytes

from .auth import AuthenticatedUser, require_user
from .db import db_conn
from .naming import build_content_disposition
from .quotas import enforce_user_quota
from .routes_media_helpers import NO_STORE_HEADERS
from .studio_projects import ProjectGone
from .studio import (
    ClipCrop,
    CutRange,
    StudioOverlayAccessError,
    StudioQueueFull,
    StudioRenderRequest,
    StudioValidationError,
    SubtitleOverlay,
    delete_user_draft,
    get_user_draft,
    save_user_draft,
)
from .studio_projects import (
    InvalidProjectState,
    ProjectPayloadTooLarge,
    create_blank_project,
    create_project_from_state,
    delete_project,
    list_jobs,
    list_projects,
    load_job_snapshot,
    open_project,
    rename_project,
)
from .studio_youtube import (
    StudioYouTubeError,
    StudioYouTubeQueueFull,
    StudioYouTubeQuotaExceeded,
    import_youtube_to_library,
)

router = APIRouter(tags=["studio"])


class StudioYouTubeImportRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    url: str = Field(min_length=10, max_length=2048)
    kind: Literal["audio", "video"] = "audio"


class StudioDraftPayload(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    draft: dict[str, Any]
    # v1.2.1.3 L1: which project this auto-save belongs to (optional for old clients).
    project_id: Optional[str] = Field(default=None, min_length=1, max_length=64)


@router.post("/api/v1/studio/render", status_code=202)
def create_studio_render(
    payload: StudioRenderRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    if payload.mode == "save":
        with db_conn(request.app.state.settings.db_path) as con:
            enforce_user_quota(con, user.id, 0)
    worker = request.app.state.studio_worker
    try:
        job = worker.submit_render(user.id, payload)
    except StudioOverlayAccessError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except StudioQueueFull as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except ProjectPayloadTooLarge as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    except StudioValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    response.headers.update(NO_STORE_HEADERS)
    return job


@router.get("/api/v1/studio/jobs/{job_id}")
def get_studio_job(
    job_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    worker = request.app.state.studio_worker
    try:
        job = worker.get_job(user.id, job_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    response.headers.update(NO_STORE_HEADERS)
    return job


@router.get("/api/v1/studio/jobs/{job_id}/download")
def download_studio_job(
    job_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_user),
) -> FileResponse:
    worker = request.app.state.studio_worker
    try:
        fpath, fname = worker.get_download_file(user.id, job_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    headers = {
        **NO_STORE_HEADERS,
        "Content-Disposition": build_content_disposition(fname),
    }
    return FileResponse(path=str(fpath), media_type="video/mp4", headers=headers)


@router.post("/api/v1/studio/youtube-import")
def studio_youtube_import(
    payload: StudioYouTubeImportRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    with db_conn(request.app.state.settings.db_path) as con:
        enforce_user_quota(con, user.id, 0)
    try:
        item = import_youtube_to_library(
            settings=request.app.state.settings,
            master_key=request.app.state.master_key,
            owner_id=user.id,
            url=payload.url,
            kind=payload.kind,
        )
    except StudioYouTubeQueueFull as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except StudioYouTubeQuotaExceeded as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc

    except StudioYouTubeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True, "item": item}


@router.get("/api/v1/studio/draft")
def read_studio_draft(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    data = get_user_draft(request.app.state.settings.db_path, user.id)
    response.headers.update(NO_STORE_HEADERS)
    return data or {"draft": None, "updated_at": None}


@router.put("/api/v1/studio/draft")
def write_studio_draft(
    payload: StudioDraftPayload,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
    project_id: Optional[str] = Query(default=None, min_length=1, max_length=64),
) -> dict[str, Any]:
    target = payload.project_id or project_id
    try:
        res = save_user_draft(request.app.state.settings.db_path, user.id, payload.draft, target)
    except ProjectGone as exc:
        raise HTTPException(status_code=404, detail="편집 프로젝트를 찾을 수 없습니다.") from exc
    except InvalidProjectState as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    response.headers.update(NO_STORE_HEADERS)
    return res


@router.delete("/api/v1/studio/draft")
def clear_studio_draft(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    delete_user_draft(request.app.state.settings.db_path, user.id)
    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True}


# ===== v1.1.0: auto-saved projects =====

class StudioProjectFromSnapshot(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    state: dict[str, Any]


def _db(request: Request) -> Any:
    return request.app.state.settings.db_path


@router.get("/api/v1/studio/projects")
def list_studio_projects(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    response.headers.update(NO_STORE_HEADERS)
    return {"items": list_projects(_db(request), user.id)}


@router.post("/api/v1/studio/projects", status_code=201)
def create_studio_project(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    """'+ 새 편집': the previous active project stays saved; a blank project becomes active."""
    response.headers.update(NO_STORE_HEADERS)
    return create_blank_project(_db(request), user.id)


@router.post("/api/v1/studio/projects/from-state", status_code=201)
def create_studio_project_from_state(
    payload: StudioProjectFromSnapshot,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    """Open a restored export snapshot as a NEW project without touching existing ones."""
    try:
        created = create_project_from_state(_db(request), user.id, payload.state)
    except ProjectPayloadTooLarge as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    except InvalidProjectState as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    response.headers.update(NO_STORE_HEADERS)
    return created


@router.get("/api/v1/studio/projects/{project_id}")
def open_studio_project(
    project_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    project = open_project(_db(request), user.id, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="편집 프로젝트를 찾을 수 없습니다.")
    response.headers.update(NO_STORE_HEADERS)
    return project


class StudioProjectRenameRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    title: str = Field(min_length=1, max_length=120)


@router.patch("/api/v1/studio/projects/{project_id}")
def rename_studio_project(
    project_id: str,
    payload: StudioProjectRenameRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    updated = rename_project(_db(request), user.id, project_id, payload.title)
    if updated is None:
        raise HTTPException(status_code=404, detail="편집 프로젝트를 찾을 수 없습니다.")
    response.headers.update(NO_STORE_HEADERS)
    return updated


@router.delete("/api/v1/studio/projects/{project_id}")
def delete_studio_project(
    project_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    active = delete_project(_db(request), user.id, project_id)
    if active is None:
        raise HTTPException(status_code=404, detail="편집 프로젝트를 찾을 수 없습니다.")
    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True, "active": active or None}


# ===== v1.1.0: persisted export jobs =====

@router.get("/api/v1/studio/jobs")
def list_studio_jobs(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    response.headers.update(NO_STORE_HEADERS)
    return {"items": list_jobs(_db(request), user.id)}


@router.get("/api/v1/studio/jobs/{job_id}/snapshot")
def get_studio_job_snapshot(
    job_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    data = load_job_snapshot(_db(request), user.id, job_id)
    if data is None:
        raise HTTPException(status_code=404, detail="편집실 작업을 찾을 수 없습니다.")
    response.headers.update(NO_STORE_HEADERS)
    return data


# ===== v1.1.0: cancel + preview save =====

@router.post("/api/v1/studio/jobs/{job_id}/cancel")
def cancel_studio_job(
    job_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    try:
        job = request.app.state.studio_worker.cancel_job(user.id, job_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    response.headers.update(NO_STORE_HEADERS)
    return job


@router.get("/api/v1/studio/jobs/{job_id}/preview")
def preview_studio_job(
    job_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_user),
) -> FileResponse:
    try:
        fpath, _fname = request.app.state.studio_worker.get_preview_file(user.id, job_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return FileResponse(path=str(fpath), media_type="video/mp4", headers=dict(NO_STORE_HEADERS))


@router.post("/api/v1/studio/jobs/{job_id}/save")
def save_studio_preview(
    job_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    with db_conn(request.app.state.settings.db_path) as con:
        enforce_user_quota(con, user.id, 0)
    try:
        job = request.app.state.studio_worker.save_preview_to_library(user.id, job_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    response.headers.update(NO_STORE_HEADERS)
    return job


class StudioWarmupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    media_ids: list[str] = Field(default_factory=list, max_length=8)


@router.post("/api/studio/warmup")
def api_studio_warmup(
    payload: StudioWarmupRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    """Asynchronously decrypt + probe user-owned media into private vault tmp_dir."""
    for k, v in NO_STORE_HEADERS.items():
        response.headers[k] = v
    if getattr(request.app.state, "vault_locked", False):
        raise HTTPException(status_code=503, detail="보관함이 잠겨 있습니다.")
    raw_ids = [str(m).strip() for m in payload.media_ids if str(m).strip()]
    unique_ids = list(dict.fromkeys(raw_ids))[:8]
    if not unique_ids:
        return {"ok": True, "cached": [], "scheduled": []}

    settings = request.app.state.settings
    placeholders = ",".join("?" for _ in unique_ids)
    with db_conn(settings.db_path) as conn:
        rows = conn.execute(
            f"""
            SELECT id, owner_id, source_name, mime_type, video_asset_id, plain_size, edited_at
            FROM media_items
            WHERE id IN ({placeholders}) AND owner_id = ? AND deleted_at IS NULL
            """,
            (*unique_ids, user.id),
        ).fetchall()
    by_id = {str(r["id"]): dict(r) for r in rows}
    if len(by_id) != len(unique_ids):
        # Reject any missing, trashed, or other-user media_id (strict anti-IDOR)
        raise HTTPException(status_code=404, detail="미디어를 찾을 수 없습니다.")

    warmup = getattr(request.app.state, "studio_warmup", None)
    if warmup is None:
        return {"ok": True, "cached": [], "scheduled": []}
    ordered_rows = [by_id[mid] for mid in unique_ids]
    res = warmup.schedule(user.id, ordered_rows)
    return {"ok": True, **res}


@router.delete("/api/studio/warmup")
def api_studio_warmup_clear(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    """Immediately wipe the calling user's Studio warm-up temp files."""
    for k, v in NO_STORE_HEADERS.items():
        response.headers[k] = v
    warmup = getattr(request.app.state, "studio_warmup", None)
    cleared = warmup.clear_user(user.id) if warmup is not None else 0
    return {"ok": True, "cleared": cleared}


class StudioPrerenderSegmentRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")
    media_id: str = Field(min_length=1, max_length=80)
    in_sec: float = Field(default=0.0, ge=0.0, le=3600.0, allow_inf_nan=False)
    out_sec: float = Field(default=0.0, ge=0.0, le=3600.0, allow_inf_nan=False)
    speed: float = Field(default=1.0, ge=0.2, le=4.0, allow_inf_nan=False)
    muted: bool = False
    volume: float = Field(default=1.0, ge=0.0, le=2.0, allow_inf_nan=False)
    subtitle: SubtitleOverlay | None = None
    cut_ranges: list[CutRange] = Field(default_factory=list, max_length=32)
    # UI sends source/1:1 as well as the render literals; reject arbitrary ratios like 999:1.
    aspect_ratio: Literal["16:9", "9:16", "1:1", "4:3", "source", "auto", "original"] = "16:9"
    fill_mode: Literal["blur", "letterbox"] = "blur"
    quality: Literal["standard", "high"] = "standard"
    resolution: Literal["auto", "original", "720p", "1080p", "4k"] = "auto"
    rotate: Literal[0, 90, 180, 270] = 0
    flip_h: bool = False
    flip_v: bool = False
    crop: ClipCrop | None = None

    @model_validator(mode="after")
    def _check_bounds(self) -> "StudioPrerenderSegmentRequest":
        if self.out_sec > 0 and self.out_sec <= self.in_sec:
            raise ValueError("클립 종료 시간은 시작 시간보다 커야 합니다.")
        for cr in self.cut_ranges:
            if cr.start < self.in_sec - 1e-3:
                raise ValueError("잘라낼 구간은 클립의 시작~종료 범위 안에 있어야 합니다.")
            if self.out_sec > 0 and cr.end > self.out_sec + 1e-3:
                raise ValueError("잘라낼 구간은 클립의 시작~종료 범위 안에 있어야 합니다.")
        return self


StudioPrerenderSegmentRequest.model_rebuild()


@router.post("/api/studio/prerender-segment")
def api_studio_prerender_segment(
    payload: StudioPrerenderSegmentRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    """Debounced per-clip background pre-render into user's private 0700 warm-up dir."""
    for k, v in NO_STORE_HEADERS.items():
        response.headers[k] = v
    if getattr(request.app.state, "vault_locked", False):
        raise HTTPException(status_code=503, detail="보관함이 잠겨 있습니다.")
    settings = request.app.state.settings
    with db_conn(settings.db_path) as conn:
        row = conn.execute(
            """
            SELECT id, owner_id, source_name, mime_type, video_asset_id, plain_size, edited_at
            FROM media_items
            WHERE id = ? AND owner_id = ? AND deleted_at IS NULL
            """,
            (payload.media_id, user.id),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="미디어를 찾을 수 없습니다.")
    warmup = getattr(request.app.state, "studio_warmup", None)
    if warmup is None:
        return {"ok": True, "key": "", "cached": False}
    res = warmup.schedule_prerender(user.id, dict(row), payload.model_dump())
    return {"ok": True, **res}


class StudioEstimateSizeRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    duration_sec: float = Field(gt=0.0, le=3600.0, allow_inf_nan=False)
    width: int = Field(default=1920, ge=64, le=MAX_STUDIO_DIM)
    height: int = Field(default=1080, ge=64, le=MAX_STUDIO_DIM)
    fps: Literal["original", "24", "30", "60"] | int = 30
    codec: Literal["h264", "hevc"] = "h264"
    quality: Literal["high", "standard", "compact"] = "standard"
    has_audio: bool = True

    @field_validator("duration_sec", "width", "height", "fps", mode="before")
    @classmethod
    def _no_bool(cls, v: Any) -> Any:
        return reject_bool(v)

    @field_validator("fps")
    @classmethod
    def _check_fps(cls, v: Any) -> int:
        if isinstance(v, float):
            raise ValueError("fps는 정수여야 합니다.")
        if isinstance(v, str):
            if v == "original":
                return 30
            if v in ("24", "30", "60"):
                return int(v)
            raise ValueError("유효하지 않은 FPS입니다.")
        if isinstance(v, int) and 1 <= v <= 120:
            return v
        raise ValueError("fps는 1~120 범위여야 합니다.")

    @model_validator(mode="after")
    def _check_pixels(self) -> "StudioEstimateSizeRequest":
        if self.width * self.height > MAX_STUDIO_PIXELS:
            raise ValueError("해상도가 최대 허용 픽셀 수(4K)를 초과했습니다.")
        return self


@router.post("/api/studio/estimate-size")
@router.post("/api/v1/studio/estimate-size")
def api_studio_estimate_size(
    payload: StudioEstimateSizeRequest,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    _ = user
    return estimate_studio_export_bytes(
        duration_sec=payload.duration_sec,
        width=payload.width,
        height=payload.height,
        fps=int(payload.fps),
        codec=payload.codec,
        quality=payload.quality,
        has_audio=payload.has_audio,
    )


@router.get("/api/v1/studio/overlay-types")
def get_studio_overlay_types(
    response: Response,
    _user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    """Return registered Studio overlay types for the Studio overlay menu."""
    response.headers.update(NO_STORE_HEADERS)
    return {"items": serialize_overlay_types()}


async def _read_template_body(request: Request, too_large: str) -> Any:
    """Read at most MAX_TEMPLATE_BYTES, rejecting oversized bodies before buffering them."""
    declared = request.headers.get("content-length")
    if declared is not None:
        if not declared.isascii() or not declared.isdigit():
            raise HTTPException(status_code=400, detail="잘못된 Content-Length입니다.")
        # Compare digit counts first: int() rejects extremely long numeric strings.
        digits = declared.lstrip("0") or "0"
        if len(digits) > 10 or int(digits) > MAX_TEMPLATE_BYTES:
            raise HTTPException(status_code=413, detail=too_large)
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_TEMPLATE_BYTES:
            raise HTTPException(status_code=413, detail=too_large)
        raw.extend(chunk)
    try:
        return json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise HTTPException(status_code=400, detail="템플릿 JSON을 읽을 수 없습니다.") from exc


async def _template_result(request: Request, response: Response, convert, too_large: str) -> dict[str, Any]:
    body = await _read_template_body(request, too_large)
    try:
        tpl = convert(body)
    except (TemplateValidationError, ValueError, TypeError, OverflowError, RecursionError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    response.headers.update(NO_STORE_HEADERS)
    return tpl


@router.post("/api/v1/studio/templates/export")
async def export_studio_template_route(
    request: Request,
    response: Response,
    _user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    """Export a portable, media-free Studio template JSON."""
    return await _template_result(request, response, export_studio_template, "템플릿 크기가 너무 큽니다.")


@router.post("/api/v1/studio/templates/import")
async def import_studio_template_route(
    request: Request,
    response: Response,
    _user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    """Validate and normalize an imported Studio template JSON."""
    return await _template_result(request, response, import_studio_template, "템플릿 크기가 64KB를 초과합니다.")


@router.post("/api/v1/studio/overlays/png", status_code=201)
async def upload_studio_overlay_png(
    request: Request,
    response: Response,
    file: UploadFile = File(...),
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    """Upload a transparent PNG for Studio image overlays (per-user, validated)."""
    if getattr(request.app.state, "vault_locked", False):
        raise HTTPException(status_code=503, detail="보관함이 잠겨 있습니다.")
    raw = await file.read(MAX_OVERLAY_PNG_BYTES + 1)
    if len(raw) > MAX_OVERLAY_PNG_BYTES:
        raise HTTPException(status_code=413, detail="PNG 파일 크기는 최대 10MB까지 지원합니다.")
    try:
        info = save_user_overlay_png(
            request.app.state.settings.vault_dir,
            user.id,
            raw,
            filename=file.filename or "overlay.png",
            master_key=getattr(request.app.state, "master_key", None),
        )
    except OverlayAssetError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    response.headers.update(NO_STORE_HEADERS)
    return info


@router.get("/api/v1/studio/overlays/png")
def list_studio_overlay_pngs(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    """List the current user's uploaded PNG overlay assets."""
    items = list_user_overlay_pngs(request.app.state.settings.vault_dir, user.id, master_key=getattr(request.app.state, "master_key", None))
    response.headers.update(NO_STORE_HEADERS)
    return {"items": items}


@router.get("/api/v1/studio/overlays/png/{asset_id}")
def get_studio_overlay_png(
    asset_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_user),
) -> Response:
    """Serve a user's own PNG overlay asset (encrypted at rest; never accessible to other users)."""
    try:
        png_bytes = read_user_overlay_png_bytes(
            request.app.state.settings.vault_dir,
            user.id,
            asset_id,
            master_key=getattr(request.app.state, "master_key", None),
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return Response(
        content=png_bytes,
        media_type="image/png",
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=3600",
        },
    )


@router.delete("/api/v1/studio/overlays/png/{asset_id}")
def remove_studio_overlay_png(
    asset_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    """Delete a user's own PNG overlay asset."""
    try:
        delete_user_overlay_png(request.app.state.settings.vault_dir, user.id, asset_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True}


class DetectSilenceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    media_id: str = Field(min_length=1, max_length=80)
    noise_db: float = Field(default=-32.0, ge=-60.0, le=-10.0)
    min_duration: float = Field(default=0.6, ge=0.2, le=10.0)
    in_sec: float = Field(default=0.0, ge=0.0)
    out_sec: Optional[float] = Field(default=None, gt=0.0)


_SILENCE_SLOTS = __import__("threading").BoundedSemaphore(2)
_SILENCE_MAX_PENDING = 8
_SILENCE_PENDING = 0
_SILENCE_LOCK = __import__("threading").Lock()
_SILENCE_JOBS: dict[str, dict[str, Any]] = {}


def _run_silence_job(
    *,
    job_id: str,
    owner_id: int,
    settings: Any,
    master_key: bytes,
    video_asset_id: str,
    dur: float,
    lo: float,
    hi: float,
    noise_db: float,
    min_duration: float,
) -> None:
    import json as _json
    import re as _re
    import shutil as _shutil
    import subprocess as _subprocess
    from pathlib import Path as _Path

    result: dict[str, Any] = {"ok": False, "status": "error", "error": "침묵 감지 실패", "intervals": [], "total_saved_sec": 0.0, "max_cuts": MAX_CUT_RANGES_PER_CLIP}
    enc = asset_path(settings.vault_dir, video_asset_id)
    _SILENCE_SLOTS.acquire()
    tmpdir: Optional[_Path] = None
    try:
        if not enc.exists():
            result["error"] = "미디어 파일을 찾을 수 없습니다."
        else:
            tmpdir = _Path(make_private_tempdir(settings, "vp-silence-"))
            src = tmpdir / "src.media"
            hdr = read_header(enc)
            with src.open("wb") as fh:
                if hdr.plain_size > 0:
                    for chunk in decrypt_range(enc, 0, hdr.plain_size - 1, master_key, owner_id, video_asset_id):
                        fh.write(chunk)
            # Audio-only (-vn): skip video decoding for speed and low CPU
            cmd = [
                ffmpeg_bin(), "-hide_banner", "-nostats",
                "-i", str(src),
                "-vn",
                "-af", f"silencedetect=noise={noise_db:.1f}dB:d={min_duration:.2f}",
                "-f", "null", "-",
            ]
            proc = _subprocess.run(cmd, capture_output=True, text=True, timeout=90, check=False)
            stderr = proc.stderr or ""
            intervals: list[dict[str, float]] = []
            re_start = _re.compile(r"silence_start:\s*([0-9.]+)")
            re_end = _re.compile(r"silence_end:\s*([0-9.]+)")
            cur_start: Optional[float] = None
            for line in stderr.splitlines():
                ms = re_start.search(line)
                if ms:
                    try:
                        cur_start = float(ms.group(1))
                    except ValueError:
                        cur_start = None
                    continue
                me = re_end.search(line)
                if me and cur_start is not None:
                    try:
                        en = float(me.group(1))
                    except ValueError:
                        cur_start = None
                        continue
                    s_pad = max(lo, cur_start) + 0.08
                    e_pad = (min(hi, en) if hi > 0 else en) - 0.08
                    if e_pad - s_pad >= max(0.25, min_duration * 0.5):
                        intervals.append({
                            "start": round(s_pad, 2),
                            "end": round(e_pad, 2),
                            "duration": round(e_pad - s_pad, 2),
                        })
                    cur_start = None
            if cur_start is not None and hi > 0:
                s_pad = max(lo, cur_start) + 0.08
                e_pad = hi - 0.08
                if e_pad - s_pad >= max(0.25, min_duration * 0.5):
                    intervals.append({
                        "start": round(s_pad, 2),
                        "end": round(e_pad, 2),
                        "duration": round(e_pad - s_pad, 2),
                    })
            truncated = len(intervals) > MAX_CUT_RANGES_PER_CLIP
            if truncated:
                intervals = sorted(intervals, key=lambda x: x["duration"], reverse=True)[:MAX_CUT_RANGES_PER_CLIP]
                intervals.sort(key=lambda x: x["start"])
            result = {
                "ok": True,
                "status": "done",
                "intervals": intervals,
                "total_saved_sec": round(sum(x["duration"] for x in intervals), 2),
                "max_cuts": MAX_CUT_RANGES_PER_CLIP,
                "truncated": truncated,
            }
    except _subprocess.TimeoutExpired:
        result["error"] = "침묵 감지 시간이 초과되었습니다."
    except Exception:
        result["error"] = "침묵 감지 중 오류가 발생했습니다."
    finally:
        if tmpdir is not None:
            _shutil.rmtree(tmpdir, ignore_errors=True)
        _SILENCE_SLOTS.release()
        with _SILENCE_LOCK:
            global _SILENCE_PENDING
            _SILENCE_PENDING = max(0, _SILENCE_PENDING - 1)

    with _SILENCE_LOCK:
        _SILENCE_JOBS[job_id] = {"owner_id": owner_id, **result}
        if len(_SILENCE_JOBS) > 128:
            oldest = next(iter(_SILENCE_JOBS))
            _SILENCE_JOBS.pop(oldest, None)

    # Push result to the user over unified SSE stream
    try:
        with db_conn(settings.db_path) as con:
            con.execute(
                "INSERT INTO user_events(owner_id, type, entity_id, extra) VALUES (?, 'studio_silence_done', ?, ?)",
                (owner_id, job_id, _json.dumps(result, ensure_ascii=False)),
            )
    except Exception:
        pass


@router.post("/api/studio/detect-silence")
def api_studio_detect_silence(
    payload: DetectSilenceRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    """Enqueue audio-only (-vn) silence detection off the request thread; pushes result via SSE."""
    import threading
    import uuid

    response.headers.update(NO_STORE_HEADERS)
    settings = request.app.state.settings
    if getattr(request.app.state, "vault_locked", False):
        raise HTTPException(status_code=503, detail="보관함이 잠겨 있습니다.")
    global _SILENCE_PENDING
    with _SILENCE_LOCK:
        if _SILENCE_PENDING >= _SILENCE_MAX_PENDING:
            raise HTTPException(
                status_code=429,
                detail="무음 분석 대기열이 가득 찼습니다. 잠시 후 다시 시도해 주세요.",
            )

    with db_conn(settings.db_path) as con:
        row = con.execute(
            "SELECT id, video_asset_id, duration_sec, mime_type FROM media_items "
            "WHERE id = ? AND owner_id = ? AND deleted_at IS NULL",
            (payload.media_id, user.id),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="미디어를 찾을 수 없습니다.")

    video_aid = str(row["video_asset_id"])
    if not asset_path(settings.vault_dir, video_aid).exists():
        raise HTTPException(status_code=404, detail="미디어 파일을 찾을 수 없습니다.")

    dur = float(row["duration_sec"] or 0.0)
    lo = max(0.0, float(payload.in_sec))
    hi = min(dur, float(payload.out_sec)) if (payload.out_sec is not None and dur > 0) else (float(payload.out_sec) if payload.out_sec else dur)
    job_id = uuid.uuid4().hex
    with _SILENCE_LOCK:
        if _SILENCE_PENDING >= _SILENCE_MAX_PENDING:
            raise HTTPException(
                status_code=429,
                detail="무음 분석 대기열이 가득 찼습니다. 잠시 후 다시 시도해 주세요.",
            )
        _SILENCE_PENDING += 1
        _SILENCE_JOBS[job_id] = {"owner_id": user.id, "ok": True, "status": "running"}

    t = threading.Thread(
        target=_run_silence_job,
        kwargs={
            "job_id": job_id,
            "owner_id": user.id,
            "settings": settings,
            "master_key": request.app.state.master_key,
            "video_asset_id": video_aid,
            "dur": dur,
            "lo": lo,
            "hi": hi,
            "noise_db": float(payload.noise_db),
            "min_duration": float(payload.min_duration),
        },
        daemon=True,
    )
    t.start()
    return {"ok": True, "job_id": job_id, "status": "running"}


@router.get("/api/studio/detect-silence/{job_id}")
def api_studio_detect_silence_status(
    job_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    response.headers.update(NO_STORE_HEADERS)
    with _SILENCE_LOCK:
        rec = _SILENCE_JOBS.get(job_id)
    if not rec or int(rec.get("owner_id", -1)) != user.id:
        raise HTTPException(status_code=404, detail="침묵 감지 작업을 찾을 수 없습니다.")
    return {k: v for k, v in rec.items() if k != "owner_id"}

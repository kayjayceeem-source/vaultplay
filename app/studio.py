"""KeepPlay v1.1.0 — Editing Studio schemas, background render worker, and user-scoped drafts."""

from __future__ import annotations
from .studio_projects import clear_active_draft
from .studio_projects import save_active_draft
from .studio_projects import get_active_draft
from .adaptive_controller import slot as _kp_slot

import concurrent.futures
import hashlib
import json
import logging
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from .color_blur import ColorGradePayload, TimedBlurRegion, MAX_TIMED_BLUR_REGIONS, reject_bool

from .auth import utc_now_iso
from .config import Settings, auto_worker_defaults
from .crypto import VaultCryptoError, decrypt_range, encrypt_file, read_header
from .db import db_conn
from .ingest import asset_path, generate_thumb
from .naming import sanitize_export_filename
from .quotas import serialized_quota_write
from .routes_media_helpers import load_collections_map as _load_collections_map, load_tags_map as _load_tags_map, serialize_media as _serialize_media
from .studio_projects import (
    mark_project_saved,
    active_project_id,
    InvalidProjectState,
    ProjectPayloadTooLarge,
    get_job_row,
    mark_interrupted_jobs,
    record_job_created,
    record_job_update,
)
from .ram_staging import make_studio_export_staging_dir
from .studio_warmup import compute_ffmpeg_threads, compute_segment_key, media_version_token
from .studio_overlay_assets import materialize_user_overlay_png, resolve_user_overlay_png
from .studio_render import (
    MAX_CUT_RANGES_PER_CLIP,
    StudioRenderCanceled,
    StudioRenderError,
    compute_kept_segments,
    render_studio_project,
    terminate_process_tree,
)

logger = logging.getLogger("vaultplay.studio")

MAX_STUDIO_CLIPS = 50
MAX_STUDIO_TOTAL_SEC = 3600.0
MAX_PER_USER_STUDIO_JOBS = 2
MAX_DRAFT_JSON_BYTES = 200 * 1024
STUDIO_JOB_TTL_SEC = 1800
# Completed mode="download" MP4s kept per user (oldest evicted beyond this).
MAX_RETAINED_DOWNLOADS_PER_USER = 3


class StudioQueueFull(RuntimeError):
    """Raised when the user already has too many concurrent Studio render jobs (HTTP 429)."""


class StudioOverlayAccessError(PermissionError):
    """Raised when an overlay asset is missing or belongs to another user (HTTP 403)."""


class StudioValidationError(ValueError):
    """Raised when clip or cut-range parameters fail semantic validation (maps to HTTP 422)."""


class CutRange(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    start: float = Field(ge=0.0, le=MAX_STUDIO_TOTAL_SEC, allow_inf_nan=False)
    end: float = Field(gt=0.0, le=MAX_STUDIO_TOTAL_SEC, allow_inf_nan=False)

    @model_validator(mode="after")
    def _check_order(self) -> "CutRange":
        if self.end <= self.start:
            raise ValueError("잘라낼 구간의 종료 시간은 시작 시간보다 커야 합니다.")
        return self


class SubtitleOverlay(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    text: str = Field(default="", max_length=120)
    position: Literal["top", "center", "bottom"] = "bottom"
    size: Literal["small", "medium", "large"] = "medium"


class ClipCrop(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    x: float = Field(default=0.0, ge=0.0, le=0.95, allow_inf_nan=False)
    y: float = Field(default=0.0, ge=0.0, le=0.95, allow_inf_nan=False)
    w: float = Field(default=1.0, ge=0.05, le=1.0, allow_inf_nan=False)
    h: float = Field(default=1.0, ge=0.05, le=1.0, allow_inf_nan=False)


MAX_STUDIO_IMAGE_OVERLAYS = 20


class StudioOverlay(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    kind: Literal["text", "image", "video", "pen"] = "text"
    text: str = Field(default="", max_length=160)
    media_id: Optional[str] = Field(default=None, max_length=80)
    overlay_asset_id: Optional[str] = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    start_sec: float = Field(default=0.0, ge=0.0, le=MAX_STUDIO_TOTAL_SEC, allow_inf_nan=False)
    end_sec: float = Field(default=3.0, gt=0.0, le=MAX_STUDIO_TOTAL_SEC, allow_inf_nan=False)
    x: float = Field(default=0.5, ge=0.0, le=1.0, allow_inf_nan=False)
    y: float = Field(default=0.5, ge=0.0, le=1.0, allow_inf_nan=False)
    w: Optional[float] = Field(default=None, ge=0.02, le=1.0, allow_inf_nan=False)
    h: Optional[float] = Field(default=None, ge=0.02, le=1.0, allow_inf_nan=False)
    scale: float = Field(default=1.0, ge=0.15, le=3.5, allow_inf_nan=False)
    z_index: int = Field(default=0, ge=0, le=1000)
    keep_aspect: bool = True
    color: str = Field(default="#ffffff", pattern=r"^#[0-9a-fA-F]{6}$")
    opacity: float = Field(default=1.0, ge=0.05, le=1.0, allow_inf_nan=False)
    chroma_key: Optional[dict[str, Any]] = Field(default=None)
    fade_in: float = Field(default=0.0, ge=0.0, le=5.0, allow_inf_nan=False)
    fade_out: float = Field(default=0.0, ge=0.0, le=5.0, allow_inf_nan=False)
    animation: Literal["none", "fade", "slide_up", "slide_down", "slide_left", "slide_right", "pop", "zoom_in"] = "none"

    @model_validator(mode="after")
    def _check_overlay(self) -> "StudioOverlay":
        if self.end_sec <= self.start_sec:
            raise ValueError("오버레이 종료 시간은 시작 시간보다 커야 합니다.")
        if self.kind in ("image", "pen") and not (self.media_id or "").strip() and not (self.overlay_asset_id or "").strip():
            raise ValueError("이미지/펜 오버레이에는 미디어 ID 또는 PNG 에셋 ID가 필요합니다.")
        if self.kind == "video" and not (self.media_id or "").strip():
            raise ValueError("비디오 오버레이에는 미디어 ID가 필요합니다.")
        return self


class StudioVideoClip(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    media_id: str = Field(min_length=1, max_length=80)
    in_sec: float = Field(default=0.0, ge=0.0, le=MAX_STUDIO_TOTAL_SEC, allow_inf_nan=False)
    out_sec: Optional[float] = Field(default=None, gt=0.0, le=MAX_STUDIO_TOTAL_SEC, allow_inf_nan=False)
    speed: float = Field(default=1.0, ge=0.2, le=4.0, allow_inf_nan=False)
    volume: float = Field(default=1.0, ge=0.0, le=2.0, allow_inf_nan=False)
    muted: bool = False
    photo_duration: float = Field(default=3.0, ge=1.0, le=30.0, allow_inf_nan=False)
    gentle_zoom: bool = False
    transition: Literal["cut", "crossfade", "fade_black", "fade_white", "wipe_left", "wipe_right", "slide_left", "slide_right", "dissolve"] = "cut"
    transition_duration: float = Field(default=0.6, ge=0.0, le=3.0, allow_inf_nan=False)
    subtitle: Optional[SubtitleOverlay] = None
    cut_ranges: list[CutRange] = Field(default_factory=list, max_length=MAX_CUT_RANGES_PER_CLIP)
    rotate: Literal[0, 90, 180, 270] = 0
    flip_h: bool = False
    flip_v: bool = False
    crop: Optional[ClipCrop] = None
    fill_x: float = Field(default=0.5, ge=0.0, le=1.0, allow_inf_nan=False)
    fill_y: float = Field(default=0.5, ge=0.0, le=1.0, allow_inf_nan=False)
    color: Optional[ColorGradePayload] = None
    timed_blurs: list[TimedBlurRegion] = Field(default_factory=list, max_length=MAX_TIMED_BLUR_REGIONS)

    @model_validator(mode="after")
    def _check_range(self) -> "StudioVideoClip":
        if self.out_sec is not None and self.out_sec <= self.in_sec:
            raise ValueError("클립 종료 시간은 시작 시간보다 커야 합니다.")
        if self.cut_ranges:
            if self.out_sec is not None:
                compute_kept_segments(self.in_sec, self.out_sec, self.cut_ranges, strict=True)
            else:
                for cr in self.cut_ranges:
                    if cr.start < self.in_sec - 1e-3:
                        raise ValueError("잘라낼 구간은 클립의 시작~종료 범위 안에 있어야 합니다.")
        return self


class StudioAudioClip(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    media_id: str = Field(min_length=1, max_length=80)
    in_sec: float = Field(default=0.0, ge=0.0, le=MAX_STUDIO_TOTAL_SEC, allow_inf_nan=False)
    out_sec: Optional[float] = Field(default=None, gt=0.0, le=MAX_STUDIO_TOTAL_SEC, allow_inf_nan=False)
    volume: float = Field(default=0.8, ge=0.0, le=2.0, allow_inf_nan=False)
    muted: bool = False
    fade_in: float = Field(default=0.0, ge=0.0, le=10.0, allow_inf_nan=False)
    fade_out: float = Field(default=0.0, ge=0.0, le=10.0, allow_inf_nan=False)
    transition: Literal["cut", "crossfade", "fade"] = "cut"
    transition_duration: float = Field(default=1.0, ge=0.0, le=3.0, allow_inf_nan=False)
    cut_ranges: list[CutRange] = Field(default_factory=list, max_length=MAX_CUT_RANGES_PER_CLIP)

    @model_validator(mode="after")
    def _check_range(self) -> "StudioAudioClip":
        if self.out_sec is not None and self.out_sec <= self.in_sec:
            raise ValueError("오디오 종료 시간은 시작 시간보다 커야 합니다.")
        if self.cut_ranges:
            if self.out_sec is not None:
                compute_kept_segments(self.in_sec, self.out_sec, self.cut_ranges, strict=True)
            else:
                for cr in self.cut_ranges:
                    if cr.start < self.in_sec - 1e-3:
                        raise ValueError("잘라낼 구간은 오디오의 시작~종료 범위 안에 있어야 합니다.")
        return self


class StudioRenderRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    title: str = Field(default="편집실 프로젝트", min_length=1, max_length=120)
    clips: list[StudioVideoClip] = Field(min_length=1, max_length=MAX_STUDIO_CLIPS)
    audio_clips: list[StudioAudioClip] = Field(default_factory=list, max_length=MAX_STUDIO_CLIPS)
    overlays: list[StudioOverlay] = Field(default_factory=list, max_length=30)
    aspect_ratio: Literal["auto", "source", "original", "16:9", "9:16", "1:1", "4:3"] = "16:9"
    fill_mode: Literal["blur", "letterbox", "cover"] = "blur"
    bgm_ducking: bool = False
    audio_cleanup: bool = False
    original_volume: float = Field(default=1.0, ge=0.0, le=2.0, allow_inf_nan=False)
    bgm_volume: float = Field(default=0.8, ge=0.0, le=2.0, allow_inf_nan=False)
    quality: Literal["high", "standard", "compact"] = "standard"
    resolution: Literal["auto", "original", "720p", "1080p", "4k"] = "auto"
    fps: Literal["original", "24", "30", "60"] | int = "original"
    codec: Literal["h264", "hevc"] = "h264"

    @field_validator("fps", mode="before")
    @classmethod
    def _validate_fps(cls, v: Any) -> Any:
        v = reject_bool(v)
        if isinstance(v, float):
            raise ValueError("fps는 정수 또는 'original'/'24'/'30'/'60'이어야 합니다.")
        if isinstance(v, int):
            if v < 1 or v > 120:
                raise ValueError("fps는 1~120 범위여야 합니다.")
            return v
        if isinstance(v, str) and v in ("original", "24", "30", "60"):
            return v
        raise ValueError("fps는 'original', '24', '30', '60' 또는 1~120 정수여야 합니다.")
    mode: Literal["save", "download", "preview"] = "save"
    project_id: Optional[str] = Field(default=None, max_length=80)
    # Optional client-side project state (UI fields included) stored as the export snapshot.
    project_snapshot: Optional[dict[str, Any]] = None

    @model_validator(mode="after")
    def _check_total_duration(self) -> "StudioRenderRequest":
        est = 0.0
        for c in self.clips:
            if c.out_sec is not None:
                kept = compute_kept_segments(c.in_sec, c.out_sec, c.cut_ranges, strict=True)
                kept_dur = sum(e - s for s, e in kept)
                est += max(0.05, kept_dur / max(0.2, c.speed))
            else:
                est += c.photo_duration
        if est > MAX_STUDIO_TOTAL_SEC:
            raise ValueError(f"전체 편집 길이는 최대 {int(MAX_STUDIO_TOTAL_SEC)}초를 넘을 수 없습니다.")
        img_ov_count = sum(1 for o in self.overlays if o.kind == "image")
        if img_ov_count > MAX_STUDIO_IMAGE_OVERLAYS:
            raise ValueError(f"이미지 오버레이는 최대 {MAX_STUDIO_IMAGE_OVERLAYS}개까지 추가할 수 있습니다.")
        return self


@dataclass
class StudioJob:
    job_id: str
    owner_id: int
    title: str
    mode: str
    status: str = "queued"
    progress: int = 0
    error: str = ""
    result_media: Optional[dict[str, Any]] = None
    download_dir: Optional[Path] = None
    download_file: Optional[Path] = None
    download_name: str = ""
    cancel_requested: bool = False
    process: Any = None
    project_id: Optional[str] = None
    preview_meta: Optional[dict[str, Any]] = None
    created_at: float = field(default_factory=time.monotonic)
    updated_at: float = field(default_factory=time.monotonic)

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "title": self.title,
            "mode": self.mode,
            "status": self.status,
            "progress": self.progress,
            "error": self.error,
            "result_media": self.result_media,
            "download_url": (
                f"/api/v1/studio/jobs/{self.job_id}/download"
                if self.mode == "download" and self.status == "done" and self.download_file
                else None
            ),
            "preview_url": (
                f"/api/v1/studio/jobs/{self.job_id}/preview"
                if self.mode == "preview" and self.status == "done" and self.download_file
                else None
            ),
            "preview_meta": self.preview_meta,
            "project_id": self.project_id,
        }


def _stream_decrypt_to_file(
    enc_path: Path,
    dst_path: Path,
    master_key: bytes,
    owner_id: int,
    asset_id: str,
) -> None:
    hdr = read_header(enc_path)
    with dst_path.open("wb") as out:
        if hdr.plain_size > 0:
            for chunk in decrypt_range(enc_path, 0, hdr.plain_size - 1, master_key, owner_id, asset_id):
                out.write(chunk)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


class StudioWorker:
    """Dedicated background worker for KeepPlay Editing Studio renders."""

    def __init__(self, settings: Settings, master_key: bytes, warmup_cache: Any = None) -> None:
        self.settings = settings
        self.master_key = master_key
        self.warmup_cache = warmup_cache
        self._max_workers = auto_worker_defaults()["studio_workers"]
        self._pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=self._max_workers,
            thread_name_prefix="vp-studio",
        )
        self._lock = threading.Lock()
        self._jobs: dict[str, StudioJob] = {}
        self._shutdown = False
        # Per-job save locks: concurrent "보관함에 저장" calls for one preview run one at a time.
        self._save_locks_guard = threading.Lock()
        self._save_locks: dict[str, list[Any]] = {}  # job_id -> [Lock, waiter/holder count]

    def start(self) -> None:
        try:
            mark_interrupted_jobs(self.settings.db_path)
        except Exception:
            logger.exception("Could not mark interrupted Studio jobs")
        with self._lock:
            if self._shutdown:
                self._shutdown = False
                self._pool = concurrent.futures.ThreadPoolExecutor(
                    max_workers=self._max_workers,
                    thread_name_prefix="vp-studio",
                )

    def stop(self) -> None:
        with self._lock:
            self._shutdown = True
            jobs = list(self._jobs.values())
            self._jobs.clear()
        self._pool.shutdown(wait=False, cancel_futures=True)
        for job in jobs:
            if job.download_dir is not None:
                shutil.rmtree(job.download_dir, ignore_errors=True)

    def _prune_old_jobs_locked(self) -> None:
        now = time.monotonic()
        stale_ids = [
            jid for jid, j in self._jobs.items()
            if j.status in ("done", "failed") and (now - j.updated_at) > STUDIO_JOB_TTL_SEC
        ]
        for jid in stale_ids:
            j = self._jobs.pop(jid, None)
            if j and j.download_dir is not None:
                shutil.rmtree(j.download_dir, ignore_errors=True)

    def _enforce_download_retention_locked(self, owner_id: int) -> list[Path]:
        """Drop the oldest retained download files beyond the per-user cap.

        Caller holds self._lock. Returns directories to delete outside the lock.
        """
        retained = sorted(
            (
                j for j in self._jobs.values()
                if j.owner_id == owner_id
                and j.mode in ("download", "preview")
                and j.status in ("done", "saved")
                and j.download_dir is not None
            ),
            key=lambda j: j.updated_at,
        )
        evicted: list[Path] = []
        excess = len(retained) - MAX_RETAINED_DOWNLOADS_PER_USER
        for job in retained[:max(0, excess)]:
            if job.download_dir is not None:
                evicted.append(job.download_dir)
            job.download_dir = None
            job.download_file = None
        return evicted

    def _verify_overlay_sources(self, owner_id: int, req: StudioRenderRequest, found: dict[str, dict[str, Any]]) -> None:
        # Validate overlay sources before queueing, so bad requests never occupy a worker.
        for o in req.overlays:
            mime = str(found[o.media_id].get("mime_type") or "").lower() if o.media_id and o.media_id in found else ""
            if o.kind in ("image", "pen"):
                if o.media_id and not mime.startswith("image/"):
                    if o.kind == "image":
                        raise ValueError("Image overlay requires an image media item")
                    raise ValueError("펜 오버레이에는 이미지 미디어가 필요합니다.")
                if o.overlay_asset_id:
                    try:
                        resolve_user_overlay_png(self.settings.vault_dir, owner_id, o.overlay_asset_id)
                    except LookupError as exc:
                        if o.kind == "image":
                            raise
                        # Same response for missing and foreign assets; does not reveal other users' assets.
                        raise StudioOverlayAccessError("오버레이 이미지를 찾을 수 없거나 접근 권한이 없습니다.") from exc
            elif o.kind == "video" and o.media_id and not mime.startswith("video/"):
                raise ValueError("비디오 오버레이에는 동영상 미디어가 필요합니다.")

    def _verify_media_ownership(
        self, owner_id: int, req: StudioRenderRequest
    ) -> dict[str, dict[str, Any]]:
        """Verify every referenced media_id belongs to owner_id and is not trashed."""
        needed = (
            {c.media_id for c in req.clips}
            | {a.media_id for a in req.audio_clips}
            | {o.media_id for o in req.overlays if o.kind in ("image", "video", "pen") and o.media_id}
        )
        found: dict[str, dict[str, Any]] = {}
        with db_conn(self.settings.db_path) as con:
            placeholders = ",".join("?" for _ in needed)
            rows = con.execute(
                f"SELECT id, owner_id, title, mime_type, duration_sec, width, height, "
                f"video_asset_id, source_name, plain_size, edited_at, deleted_at "
                f"FROM media_items WHERE owner_id = ? AND deleted_at IS NULL AND id IN ({placeholders})",
                [owner_id, *sorted(needed)],
            ).fetchall()
            for r in rows:
                found[str(r["id"])] = dict(r)
        missing = needed - set(found.keys())
        if missing:
            raise LookupError("선택한 미디어를 찾을 수 없거나 접근 권한이 없습니다.")
        # Also ensure audio_clips aren't photos
        for a in req.audio_clips:
            mime = str(found[a.media_id].get("mime_type") or "")
            if mime.startswith("image/"):
                raise ValueError("사진 파일은 오디오 트랙에 넣을 수 없습니다.")
        self._verify_overlay_sources(owner_id, req, found)
        # Ensure video clips aren't audio-only
        for c in req.clips:
            mime = str(found[c.media_id].get("mime_type") or "")
            if mime.startswith("audio/"):
                raise ValueError("오디오 파일은 영상 트랙에 넣을 수 없습니다.")
        # Check actual planned duration & cut_ranges against DB durations
        est_total = 0.0
        for c in req.clips:
            meta = found[c.media_id]
            mime = str(meta.get("mime_type") or "")
            if mime.startswith("image/"):
                est_total += c.photo_duration
            else:
                src_d = float(meta.get("duration_sec") or 0.0)
                out_s = c.out_sec if c.out_sec is not None else (src_d if src_d > 0 else 1.0)
                if src_d > 0 and out_s > src_d + 0.05:
                    out_s = src_d
                try:
                    kept = compute_kept_segments(c.in_sec, out_s, c.cut_ranges, strict=True)
                except ValueError as exc:
                    raise StudioValidationError(str(exc)) from exc
                est_total += max(0.05, sum(e - s for s, e in kept) / max(0.2, c.speed))
        for a in req.audio_clips:
            if a.cut_ranges:
                ameta = found[a.media_id]
                asrc_d = float(ameta.get("duration_sec") or 0.0)
                aout_s = a.out_sec if a.out_sec is not None else (asrc_d if asrc_d > 0 else 1.0)
                if asrc_d > 0 and aout_s > asrc_d + 0.05:
                    aout_s = asrc_d
                try:
                    compute_kept_segments(a.in_sec, aout_s, a.cut_ranges, strict=True)
                except ValueError as exc:
                    raise StudioValidationError(str(exc)) from exc
        if est_total > MAX_STUDIO_TOTAL_SEC:
            raise ValueError(f"전체 편집 길이는 최대 {int(MAX_STUDIO_TOTAL_SEC)}초를 넘을 수 없습니다.")
        return found

    def _resolve_owned_project_id(self, owner_id: int, project_id: Optional[str]) -> Optional[str]:
        """Use the requested project only if owner_id owns it; otherwise fall back to the active one (I3)."""
        requested = (project_id or "").strip()
        if requested:
            with db_conn(self.settings.db_path) as con:
                row = con.execute(
                    "SELECT id FROM studio_projects WHERE id = ? AND user_id = ?",
                    (requested, owner_id),
                ).fetchone()
            if row is not None:
                return requested
        return active_project_id(self.settings.db_path, owner_id)

    def submit_render(self, owner_id: int, req: StudioRenderRequest) -> dict[str, Any]:
        media_map = self._verify_media_ownership(owner_id, req)
        with self._lock:
            self._prune_old_jobs_locked()
            active = sum(
                1 for j in self._jobs.values()
                if j.owner_id == owner_id and j.status in ("queued", "running")
            )
            if active >= MAX_PER_USER_STUDIO_JOBS:
                raise StudioQueueFull("동시에 진행할 수 있는 편집실 내보내기 한도를 초과했습니다. 잠시 후 다시 시도해 주세요.")
            job_id = uuid.uuid4().hex
            job = StudioJob(job_id=job_id, owner_id=owner_id, title=derive_export_title(req), mode=req.mode)
            job.project_id = self._resolve_owned_project_id(owner_id, req.project_id)
            self._jobs[job_id] = job
            snapshot = req.project_snapshot or req.model_dump(mode="json", exclude={"project_snapshot"})
            snapshot_bytes = len(json.dumps(snapshot, ensure_ascii=False, allow_nan=False).encode("utf-8"))
            if snapshot_bytes > MAX_DRAFT_JSON_BYTES:
                self._jobs.pop(job_id, None)
                raise ProjectPayloadTooLarge("편집 프로젝트 데이터 크기가 한도를 초과했습니다.")
            try:
                record_job_created(
                    self.settings.db_path, owner_id, job_id, job.title, job.mode, snapshot, job.project_id
                )
            except Exception:
                self._jobs.pop(job_id, None)
                raise
            self._pool.submit(self._run_job, job_id, owner_id, req, media_map)
            return job.to_dict()

    def get_job(self, owner_id: int, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is not None and job.owner_id == owner_id:
                return job.to_dict()
            if job is not None:
                raise LookupError("편집실 작업을 찾을 수 없습니다.")
        # Not in memory (server restarted or job pruned): fall back to the persisted history.
        row = get_job_row(self.settings.db_path, owner_id, job_id)
        if row is None:
            raise LookupError("편집실 작업을 찾을 수 없습니다.")
        return {
            "job_id": str(row["job_id"]),
            "title": str(row["title"]),
            "mode": str(row["mode"]),
            "status": str(row["status"]),
            "progress": int(row["progress"]),
            "error": str(row["error"] or ""),
            "result_media": None,
            "output_media_id": row["output_media_id"],
            "download_url": None,
        }

    def get_download_file(self, owner_id: int, job_id: str) -> tuple[Path, str]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.owner_id != owner_id:
                raise LookupError("다운로드 파일을 찾을 수 없습니다.")
            if job.status != "done" or job.download_file is None or not job.download_file.is_file():
                raise LookupError("다운로드 가능한 결과 파일이 없습니다.")
            return job.download_file, job.download_name

    def _set_job(self, job_id: str, **updates: Any) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            # A canceled job is terminal: late progress/done updates must not revive it.
            if job.status == "canceled" or (job.cancel_requested and updates.get("status") in ("running", "done")):
                if job.status != "canceled":
                    job.status = "canceled"
                job.updated_at = time.monotonic()
            else:
                for k, v in updates.items():
                    setattr(job, k, v)
                job.updated_at = time.monotonic()
            status = job.status
            progress = job.progress
            error = job.error
            output_id = None
            if isinstance(job.result_media, dict) and job.result_media.get("id"):
                output_id = str(job.result_media["id"])
        # Persist status transitions so the 작업 tab history survives restarts.
        if any(k in updates for k in ("status", "error", "result_media")):
            try:
                record_job_update(
                    self.settings.db_path,
                    job_id,
                    status=status,
                    progress=progress,
                    error=error,
                    output_media_id=output_id,
                )
            except Exception:
                logger.exception("Could not persist Studio job %s", job_id)

    # ===== cancellation =====

    def _is_cancel_requested(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            return bool(job and job.cancel_requested)

    def _raise_if_canceled(self, job_id: str) -> None:
        if self._is_cancel_requested(job_id):
            raise StudioRenderCanceled()

    def _set_process(self, job_id: str, proc: Any) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is not None:
                job.process = proc

    def _job_title(self, job_id: str) -> str:
        with self._lock:
            job = self._jobs.get(job_id)
            return job.title if job else ""

    def _finish_canceled(self, job_id: str) -> None:
        self._set_job(job_id, status="canceled", error="")

    def cancel_job(self, owner_id: int, job_id: str) -> dict[str, Any]:
        """Request cancellation; kills the running FFmpeg process group immediately."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.owner_id != owner_id:
                raise LookupError("편집실 작업을 찾을 수 없습니다.")
            proc = None
            if job.status in ("queued", "running"):
                job.cancel_requested = True
                job.status = "canceled"
                proc = job.process
            result = job.to_dict()
        if proc is not None:
            terminate_process_tree(proc)
        return result

    def get_preview_file(self, owner_id: int, job_id: str) -> tuple[Path, str]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.owner_id != owner_id:
                raise LookupError("미리보기 파일을 찾을 수 없습니다.")
            if job.mode != "preview" or job.status not in ("done", "saved"):
                raise LookupError("미리보기 파일을 찾을 수 없습니다.")
            if job.download_file is None or not job.download_file.is_file():
                raise LookupError("미리보기 파일이 만료되었습니다. 편집 완료를 다시 눌러 주세요.")
            return job.download_file, job.download_name

    def _acquire_save_lock(self, job_id: str) -> threading.Lock:
        with self._save_locks_guard:
            entry = self._save_locks.get(job_id)
            if entry is None:
                entry = [threading.Lock(), 0]
                self._save_locks[job_id] = entry
            entry[1] += 1
        entry[0].acquire()
        return entry[0]

    def _release_save_lock(self, job_id: str, lock: threading.Lock) -> None:
        lock.release()
        with self._save_locks_guard:
            entry = self._save_locks.get(job_id)
            if entry is not None and entry[0] is lock:
                entry[1] -= 1
                if entry[1] <= 0:
                    del self._save_locks[job_id]

    def save_preview_to_library(self, owner_id: int, job_id: str) -> dict[str, Any]:
        """보관함에 저장 from QuickView: encrypt the finished preview and record the saved baseline.

        Serialized per job so concurrent saves of the same preview are idempotent:
        the first call saves, later calls return the same saved media item.
        """
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.owner_id != owner_id or job.mode != "preview":
                raise LookupError("미리보기 작업을 찾을 수 없습니다.")
        lock = self._acquire_save_lock(job_id)
        try:
            return self._save_preview_locked(owner_id, job_id)
        finally:
            self._release_save_lock(job_id, lock)

    def _saved_media_by_sha(self, owner_id: int, sha_hex: str) -> dict[str, Any] | None:
        with db_conn(self.settings.db_path) as con:
            row = con.execute(
                "SELECT m.*, mp.title AS parent_title, wp.position_sec, wp.updated_at AS progress_updated_at "
                "FROM media_items m "
                "LEFT JOIN watch_progress wp ON wp.media_id = m.id AND wp.user_id = ? "
                "LEFT JOIN media_items mp ON mp.id = m.parent_media_id "
                "WHERE m.owner_id = ? AND m.source_sha256 = ?",
                (owner_id, owner_id, sha_hex),
            ).fetchone()
            if row is None:
                return None
            mid = str(row["id"])
            tags = _load_tags_map(con, [mid]).get(mid, [])
            cols = _load_collections_map(con, [mid]).get(mid, [])
        return _serialize_media(row, tags, cols)

    def _save_preview_locked(self, owner_id: int, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.owner_id != owner_id or job.mode != "preview":
                raise LookupError("미리보기 작업을 찾을 수 없습니다.")
            if job.status == "saved" and job.result_media is not None:
                return job.to_dict()
            if job.status != "done" or job.download_file is None or not job.download_file.is_file():
                raise LookupError("저장할 미리보기가 없습니다. 편집 완료를 다시 눌러 주세요.")
            src = job.download_file
            title = job.title or "편집실 영상"
            project_id = job.project_id
        meta = job.preview_meta or {}
        new_id = uuid.uuid4().hex
        new_vid_aid = uuid.uuid4().hex
        new_vid_dst = asset_path(self.settings.vault_dir, new_vid_aid)
        written: list[Path] = [new_vid_dst]
        encrypt_file(src, new_vid_dst, self.master_key, owner_id, new_vid_aid)
        thumb_jpg = src.parent / "thumb.jpg"
        new_thumb_aid = ""
        thumb_size = 0
        duration = float(meta.get("duration_sec") or 0.0)
        try:
            generate_thumb(
                src,
                thumb_jpg,
                duration,
                at_sec=min(1.0, max(0.0, duration * 0.2)),
                threads=compute_ffmpeg_threads(max(1, active_renders)),
            )
            if thumb_jpg.is_file() and thumb_jpg.stat().st_size > 0:
                new_thumb_aid = f"thb_{uuid.uuid4().hex}"
                thumb_dst = asset_path(self.settings.vault_dir, new_thumb_aid)
                encrypt_file(thumb_jpg, thumb_dst, self.master_key, owner_id, new_thumb_aid)
                written.append(thumb_dst)
                thumb_size = thumb_jpg.stat().st_size
        except Exception:
            new_thumb_aid = ""
            thumb_size = 0
        finally:
            thumb_jpg.unlink(missing_ok=True)
        size_bytes = src.stat().st_size
        sha_hex = _sha256_file(src)
        try:
            cols, row, tags, sha_hex = _save_preview_locked_part(duration, meta, new_id, new_thumb_aid, new_vid_aid, owner_id, self, size_bytes, src, thumb_size, title)
        except sqlite3.IntegrityError:
            # Same content already stored for this owner (e.g. saved earlier or by another job):
            # drop our freshly written files and answer with the existing library item.
            for pth in written:
                pth.unlink(missing_ok=True)
            existing = self._saved_media_by_sha(owner_id, sha_hex)
            if existing is None:
                raise
            self._set_job(job_id, status="saved", result_media=existing)
            with self._lock:
                return self._jobs[job_id].to_dict()
        except Exception:
            for pth in written:
                pth.unlink(missing_ok=True)
            raise
        media = _serialize_media(row, tags, cols)
        self._set_job(job_id, status="saved", result_media=media)
        snapshot_row = get_job_row(self.settings.db_path, owner_id, job_id)
        if snapshot_row and snapshot_row.get("project_snapshot_json"):
            try:
                snap = json.loads(snapshot_row["project_snapshot_json"])
                if isinstance(snap, dict):
                    mark_project_saved(self.settings.db_path, owner_id, project_id, snap)
            except json.JSONDecodeError:
                pass
        with self._lock:
            return self._jobs[job_id].to_dict()

    def _run_job(
        self,
        job_id: str,
        owner_id: int,
        req: StudioRenderRequest,
        media_map: dict[str, dict[str, Any]],
    ) -> None:

        with _kp_slot("studio", interactive=True):
                if self._is_cancel_requested(job_id):
                    self._finish_canceled(job_id)
                    return
                self._set_job(job_id, status="running", progress=5)
                if self.warmup_cache is not None and hasattr(self.warmup_cache, "begin_priority_render"):
                    self.warmup_cache.begin_priority_render()
                work_dir = make_studio_export_staging_dir(self.settings, prefix="vp-studio-")
                keep_work_dir = False
                written_assets: list[Path] = []
                try:
                    # Reuse warm-up cache when available; decrypt only misses into work_dir
                    decrypted: dict[str, Path] = {}
                    cached_probes: dict[str, Any] = {}
                    for mid, meta in media_map.items():
                        if self.warmup_cache is not None:
                            warm_entry = self.warmup_cache.get(owner_id, mid, expected_version=media_version_token(meta))
                            if warm_entry is not None and warm_entry.path.exists():
                                decrypted[mid] = warm_entry.path
                                cached_probes[mid] = warm_entry.probe
                                self._raise_if_canceled(job_id)
                                continue
                        ext = Path(str(meta.get("source_name") or "")).suffix.lower()
                        if not ext:
                            mime = str(meta.get("mime_type") or "")
                            if mime.startswith("image/"):
                                ext = ".jpg" if "jpeg" in mime else ".png"
                            elif mime.startswith("audio/"):
                                ext = ".mp3" if "mpeg" in mime else ".m4a"
                            else:
                                ext = ".mp4"
                        dst = work_dir / f"src_{mid}{ext}"
                        aid = str(meta["video_asset_id"])
                        try:
                            _stream_decrypt_to_file(
                                asset_path(self.settings.vault_dir, aid),
                                dst,
                                self.master_key,
                                owner_id,
                                aid,
                            )
                        except VaultCryptoError as exc:
                            raise StudioRenderError("원본 미디어를 복호화할 수 없습니다.") from exc
                        decrypted[mid] = dst
                        self._raise_if_canceled(job_id)

                    audio_specs, clip_specs = _run_job_part(cached_probes, decrypted, media_map, owner_id, req, self)

                    out_mp4 = work_dir / "studio_export.mp4"
                    with self._lock:
                        active_renders = sum(1 for j in self._jobs.values() if j.status == 'running')
                    overlay_specs: list[dict[str, Any]] = []
                    for ov in req.overlays:
                        item: dict[str, Any] = {
                            "kind": ov.kind,
                            "text": ov.text,
                            "start_sec": ov.start_sec,
                            "end_sec": ov.end_sec,
                            "x": ov.x,
                            "y": ov.y,
                            "w": ov.w,
                            "h": ov.h,
                            "scale": ov.scale,
                            "z_index": ov.z_index,
                            "keep_aspect": ov.keep_aspect,
                            "color": ov.color,
                            "opacity": ov.opacity,
                            "fade_in": ov.fade_in,
                            "fade_out": ov.fade_out,
                            "animation": ov.animation,
                        }
                        if ov.kind in ("image", "pen"):
                            if ov.overlay_asset_id:
                                ov_tmp = work_dir / f"ov_{ov.overlay_asset_id}.png"
                                item["path"] = str(
                                    materialize_user_overlay_png(
                                        self.settings.vault_dir,
                                        owner_id,
                                        ov.overlay_asset_id,
                                        ov_tmp,
                                        master_key=self.master_key,
                                    )
                                )
                            elif ov.media_id and ov.media_id in decrypted:
                                item["path"] = str(decrypted[ov.media_id])
                        elif ov.kind == "video":
                            if ov.media_id and ov.media_id in decrypted:
                                item["path"] = str(decrypted[ov.media_id])
                            if ov.chroma_key:
                                item["chroma_key"] = ov.chroma_key
                        overlay_specs.append(item)

                    ver = render_studio_project(
                        clips=clip_specs,
                        audio_clips=audio_specs,
                        overlays=overlay_specs,
                        aspect_ratio=req.aspect_ratio,
                        fill_mode=req.fill_mode,
                        bgm_ducking=req.bgm_ducking,
                        audio_cleanup=req.audio_cleanup,
                        original_volume=req.original_volume,
                        bgm_volume=req.bgm_volume,
                        quality=req.quality,
                        resolution=req.resolution,
                        fps=req.fps,
                        codec=req.codec,
                        work_dir=work_dir,
                        out_path=out_mp4,
                        threads=self.settings.ffmpeg_threads,
                        on_progress=lambda pct: self._set_job(job_id, progress=pct),
                        should_cancel=lambda: self._is_cancel_requested(job_id),
                        on_process=lambda proc: self._set_process(job_id, proc),
                    )
                    # Never save/encrypt output of a job that was canceled meanwhile.
                    self._raise_if_canceled(job_id)

                    self._finalize_studio_job(job_id, owner_id, req, out_mp4, ver, work_dir, written_assets)
                except StudioRenderCanceled:
                    for p in written_assets:
                        try:
                            p.unlink(missing_ok=True)
                        except OSError:
                            pass
                    self._finish_canceled(job_id)
                except Exception as exc:
                    if self._is_cancel_requested(job_id):
                        for p in written_assets:
                            try:
                                p.unlink(missing_ok=True)
                            except OSError:
                                pass
                        self._finish_canceled(job_id)
                        return
                    for p in written_assets:
                        try:
                            p.unlink(missing_ok=True)
                        except OSError:
                            pass
                    logger.exception("Studio render job %s failed", job_id)
                    # Only our own user-facing errors are shown; anything else (OSError etc.)
                    # may embed server paths, so return a generic message.
                    if isinstance(exc, (StudioRenderError, ValueError)) and str(exc):
                        client_error = str(exc)
                    else:
                        client_error = "편집실 내보내기에 실패했습니다."
                    self._set_job(job_id, status="failed", error=client_error)
                finally:
                    if self.warmup_cache is not None and hasattr(self.warmup_cache, "end_priority_render"):
                        self.warmup_cache.end_priority_render()
                    if not keep_work_dir:
                        shutil.rmtree(work_dir, ignore_errors=True)
                    # If a cancel landed right as the output was being kept, drop the kept file too.
                    if self._is_cancel_requested(job_id):
                        with self._lock:
                            job = self._jobs.get(job_id)
                            stale_dir = job.download_dir if job is not None else None
                            if job is not None:
                                job.download_dir = None
                                job.download_file = None
                        if stale_dir is not None:
                            shutil.rmtree(stale_dir, ignore_errors=True)

    def _finalize_studio_job(self, job_id, owner_id, req, out_mp4, ver, work_dir, written_assets):
        if req.mode == "save":
            new_id = uuid.uuid4().hex
            _finalize_studio_job_part(job_id, new_id, out_mp4, owner_id, req, self, ver, work_dir, written_assets)
        else:
            # mode == "download" or "preview": keep the MP4 in a minimal temp dir (bounded per user).
            dl_dir = Path(tempfile.mkdtemp(dir=self.settings.tmp_dir, prefix="vp-stdl-"))
            dl_name = sanitize_export_filename(self._job_title(job_id) or derive_export_title(req), ".mp4")
            dl_file = dl_dir / "export.mp4"
            shutil.move(str(out_mp4), str(dl_file))
            self._set_job(
                job_id,
                status="done",
                progress=100,
                download_dir=dl_dir,
                download_file=dl_file,
                download_name=dl_name,
                preview_meta={
                    "duration_sec": ver.duration_sec,
                    "width": ver.width,
                    "height": ver.height,
                    "fps": ver.fps,
                    "codec": ver.video_codec,
                },
            )
            with self._lock:
                evicted_dirs = self._enforce_download_retention_locked(owner_id)
            for old_dir in evicted_dirs:
                shutil.rmtree(old_dir, ignore_errors=True)



def get_user_draft(db_path: Path, owner_id: int) -> Optional[dict[str, Any]]:
    """Legacy draft read: returns the user's active Studio project."""

    return get_active_draft(db_path, owner_id)


def save_user_draft(
    db_path: Path, owner_id: int, draft: dict[str, Any], project_id: Optional[str] = None
) -> dict[str, Any]:
    """Legacy draft write: auto-saves into the user's active Studio project.

    When ``project_id`` is given, saves into that project and raises ProjectGone
    if it was deleted (see studio_projects.save_active_draft).
    """

    try:
        return save_active_draft(db_path, owner_id, draft, project_id)
    except ProjectPayloadTooLarge as exc:
        raise ValueError(str(exc)) from exc
    except InvalidProjectState as exc:
        raise InvalidProjectState(str(exc)) from exc


def delete_user_draft(db_path: Path, owner_id: int) -> None:
    """Legacy draft delete: empties the active Studio project."""

    clear_active_draft(db_path, owner_id)


DEFAULT_PROJECT_TITLES = {"", "새 편집 프로젝트", "편집실 프로젝트"}


def derive_export_title(req: "StudioRenderRequest") -> str:
    """Auto filename/title: customized project title, else the first clip's title.

    F050: the saved video carries an "(편집)" mark, like quick-edit copies.
    """
    return _with_edit_mark(_derive_export_base_title(req))


def _with_edit_mark(title: str) -> str:
    title = title.strip()
    if title.endswith("(편집)"):
        return title[:120]
    return title[:113].rstrip() + " (편집)"


def _derive_export_base_title(req: "StudioRenderRequest") -> str:
    title = (req.title or "").strip()
    if title not in DEFAULT_PROJECT_TITLES:
        return title[:120]
    snap = req.project_snapshot if isinstance(req.project_snapshot, dict) else {}
    clips = snap.get("clips") if isinstance(snap.get("clips"), list) else []
    for clip in clips:
        if isinstance(clip, dict):
            clip_title = str(clip.get("title") or "").strip()
            if clip_title:
                return clip_title[:120]
    return "편집실 영상"


def _save_preview_locked_part(duration, meta, new_id, new_thumb_aid, new_vid_aid, owner_id, self, size_bytes, src, thumb_size, title):
    sha_hex = _sha256_file(src)
    now = utc_now_iso()
    width = int(meta.get("width") or 0)
    height = int(meta.get("height") or 0)
    fps = float(meta.get("fps") or 30.0)
    codec = str(meta.get("codec") or "h264")
    with serialized_quota_write(self.settings.db_path, owner_id, size_bytes + thumb_size) as con:
        con.execute(
            "INSERT INTO media_items "
            "(id, owner_id, title, channel, description, duration_sec, width, height, "
            " fps, codec, mime_type, plain_size, video_asset_id, thumb_asset_id, "
            " preview_asset_id, source_name, source_sha256, parent_media_id, edited_at, "
            " deleted_at, favorite, created_at, ingested_at) "
            "VALUES (?, ?, ?, '편집실', '', ?, ?, ?, ?, ?, 'video/mp4', ?, ?, ?, '', ?, ?, NULL, ?, NULL, 0, ?, ?)",
            (
                new_id, owner_id, title, duration, width, height, fps, codec,
                size_bytes, new_vid_aid, new_thumb_aid,
                sanitize_export_filename(title, ".mp4"), sha_hex, now, now, now,
            ),
        )
        row = con.execute(
            "SELECT m.*, mp.title AS parent_title, wp.position_sec, wp.updated_at AS progress_updated_at "
            "FROM media_items m "
            "LEFT JOIN watch_progress wp ON wp.media_id = m.id AND wp.user_id = ? "
            "LEFT JOIN media_items mp ON mp.id = m.parent_media_id "
            "WHERE m.id = ? AND m.owner_id = ?",
            (owner_id, new_id, owner_id),
        ).fetchone()
        tags = _load_tags_map(con, [new_id]).get(new_id, [])
        cols = _load_collections_map(con, [new_id]).get(new_id, [])
    return cols, row, tags, sha_hex



def _finalize_studio_job_part(job_id, new_id, out_mp4, owner_id, req, self, ver, work_dir, written_assets):
    new_vid_aid = uuid.uuid4().hex
    new_vid_dst = asset_path(self.settings.vault_dir, new_vid_aid)
    encrypt_file(out_mp4, new_vid_dst, self.master_key, owner_id, new_vid_aid)
    written_assets.append(new_vid_dst)

    thumb_jpg = work_dir / "thumb.jpg"
    new_thumb_aid = ""
    thumb_size = 0
    try:
        generate_thumb(
            out_mp4,
            thumb_jpg,
            ver.duration_sec,
            at_sec=min(1.0, max(0.0, ver.duration_sec * 0.2)),
            threads=self.settings.ffmpeg_threads,
        )
        if thumb_jpg.is_file() and thumb_jpg.stat().st_size > 0:
            new_thumb_aid = f"thb_{uuid.uuid4().hex}"
            thumb_dst = asset_path(self.settings.vault_dir, new_thumb_aid)
            encrypt_file(thumb_jpg, thumb_dst, self.master_key, owner_id, new_thumb_aid)
            written_assets.append(thumb_dst)
            thumb_size = thumb_jpg.stat().st_size
    except Exception:
        new_thumb_aid = ""
        thumb_size = 0

    sha_hex = _sha256_file(out_mp4)
    now = utc_now_iso()
    clean_title = self._job_title(job_id) or derive_export_title(req)
    src_name = sanitize_export_filename(clean_title, ".mp4")
    with serialized_quota_write(self.settings.db_path, owner_id, ver.size_bytes + thumb_size) as con:
        con.execute(
            "INSERT INTO media_items "
            "(id, owner_id, title, channel, description, duration_sec, width, height, "
            " fps, codec, mime_type, plain_size, video_asset_id, thumb_asset_id, "
            " preview_asset_id, source_name, source_sha256, parent_media_id, edited_at, "
            " deleted_at, favorite, created_at, ingested_at) "
            "VALUES (?, ?, ?, '편집실', '', ?, ?, ?, ?, ?, 'video/mp4', ?, ?, ?, '', ?, ?, NULL, ?, NULL, 0, ?, ?)",
            (
                new_id,
                owner_id,
                clean_title,
                ver.duration_sec,
                ver.width,
                ver.height,
                ver.fps,
                ver.video_codec,
                ver.size_bytes,
                new_vid_aid,
                new_thumb_aid,
                src_name,
                sha_hex,
                now,
                now,
                now,
            ),
        )
        row = con.execute(
            "SELECT m.*, mp.title AS parent_title, wp.position_sec, wp.updated_at AS progress_updated_at "
            "FROM media_items m "
            "LEFT JOIN watch_progress wp ON wp.media_id = m.id AND wp.user_id = ? "
            "LEFT JOIN media_items mp ON mp.id = m.parent_media_id "
            "WHERE m.id = ? AND m.owner_id = ?",
            (owner_id, new_id, owner_id),
        ).fetchone()
        tags = _load_tags_map(con, [new_id]).get(new_id, [])
        cols = _load_collections_map(con, [new_id]).get(new_id, [])
    written_assets.clear()
    self._set_job(
        job_id,
        status="done",
        progress=100,
        result_media=_serialize_media(row, tags, cols),
    )



def _run_job_part(cached_probes, decrypted, media_map, owner_id, req, self):
    clip_specs: list[dict[str, Any]] = []
    for c in req.clips:
        meta = media_map[c.media_id]
        mime = str(meta.get("mime_type") or "")
        seg_spec = {
            "in_sec": c.in_sec,
            "out_sec": c.out_sec,
            "speed": c.speed,
            "volume": c.volume,
            "muted": c.muted,
            "subtitle": c.subtitle.model_dump() if c.subtitle else None,
            "cut_ranges": [{"start": r.start, "end": r.end} for r in c.cut_ranges],
            "aspect_ratio": req.aspect_ratio,
            "fill_mode": req.fill_mode,
            "quality": req.quality,
            "resolution": req.resolution,
            "rotate": c.rotate,
            "flip_h": c.flip_h,
            "flip_v": c.flip_v,
            "crop": c.crop.model_dump() if c.crop else None,
        }
        pre_path = None
        if self.warmup_cache is not None:
            pre_p = self.warmup_cache.get_segment(owner_id, compute_segment_key(owner_id, c.media_id, seg_spec), expected_version=media_version_token(meta))
            if pre_p is not None and pre_p.exists():
                pre_path = str(pre_p)
        clip_specs.append({
            "path": str(decrypted[c.media_id]),
            "cached_probe": cached_probes.get(c.media_id),
            "prerendered_path": pre_path,
            "is_image": mime.startswith("image/"),
            "in_sec": c.in_sec,
            "out_sec": c.out_sec,
            "speed": c.speed,
            "volume": c.volume,
            "muted": c.muted,
            "photo_duration": c.photo_duration,
            "gentle_zoom": c.gentle_zoom,
            "transition": c.transition,
            "transition_duration": c.transition_duration,
            "subtitle": c.subtitle.model_dump() if c.subtitle else None,
            "cut_ranges": [{"start": r.start, "end": r.end} for r in c.cut_ranges],
            "rotate": c.rotate,
            "flip_h": c.flip_h,
            "flip_v": c.flip_v,
            "crop": c.crop.model_dump() if c.crop else None,
            "fill_x": c.fill_x,
            "fill_y": c.fill_y,
            "color": c.color.model_dump() if c.color else None,
            "timed_blurs": [tb.model_dump() for tb in c.timed_blurs],
        })

    audio_specs: list[dict[str, Any]] = []
    for a in req.audio_clips:
        audio_specs.append({
            "path": str(decrypted[a.media_id]),
            "in_sec": a.in_sec,
            "out_sec": a.out_sec,
            "volume": a.volume,
            "muted": a.muted,
            "fade_in": a.fade_in,
            "fade_out": a.fade_out,
            "transition": a.transition,
            "transition_duration": a.transition_duration,
            "cut_ranges": [{"start": r.start, "end": r.end} for r in a.cut_ranges],
        })
    return audio_specs, clip_specs


"""KeepPlay v1.1.0 — Editing Studio schemas, background render worker, and user-scoped drafts."""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import logging
import shutil
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .auth import utc_now_iso
from .config import Settings
from .crypto import VaultCryptoError, decrypt_range, encrypt_file, read_header
from .db import db_conn
from .ingest import asset_path, generate_thumb
from .naming import sanitize_export_filename
from .quotas import serialized_quota_write
from .routes_media import _load_collections_map, _load_tags_map, _serialize_media
from .studio_render import StudioRenderError, render_studio_project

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


class SubtitleOverlay(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    text: str = Field(default="", max_length=120)
    position: Literal["top", "center", "bottom"] = "bottom"
    size: Literal["small", "medium", "large"] = "medium"


class StudioVideoClip(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    media_id: str = Field(min_length=1, max_length=80)
    in_sec: float = Field(default=0.0, ge=0.0, le=MAX_STUDIO_TOTAL_SEC, allow_inf_nan=False)
    out_sec: Optional[float] = Field(default=None, gt=0.0, le=MAX_STUDIO_TOTAL_SEC, allow_inf_nan=False)
    speed: float = Field(default=1.0, ge=0.5, le=2.0, allow_inf_nan=False)
    volume: float = Field(default=1.0, ge=0.0, le=2.0, allow_inf_nan=False)
    muted: bool = False
    photo_duration: float = Field(default=3.0, ge=1.0, le=30.0, allow_inf_nan=False)
    gentle_zoom: bool = False
    transition: Literal["cut", "crossfade", "fade_black"] = "cut"
    transition_duration: float = Field(default=0.6, ge=0.0, le=3.0, allow_inf_nan=False)
    subtitle: Optional[SubtitleOverlay] = None

    @model_validator(mode="after")
    def _check_range(self) -> "StudioVideoClip":
        if self.out_sec is not None and self.out_sec <= self.in_sec:
            raise ValueError("클립 종료 시간은 시작 시간보다 커야 합니다.")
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

    @model_validator(mode="after")
    def _check_range(self) -> "StudioAudioClip":
        if self.out_sec is not None and self.out_sec <= self.in_sec:
            raise ValueError("오디오 종료 시간은 시작 시간보다 커야 합니다.")
        return self


class StudioRenderRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    title: str = Field(default="편집실 프로젝트", min_length=1, max_length=120)
    clips: list[StudioVideoClip] = Field(min_length=1, max_length=MAX_STUDIO_CLIPS)
    audio_clips: list[StudioAudioClip] = Field(default_factory=list, max_length=MAX_STUDIO_CLIPS)
    aspect_ratio: Literal["16:9", "9:16", "auto"] = "16:9"
    fill_mode: Literal["blur", "letterbox"] = "blur"
    bgm_ducking: bool = False
    original_volume: float = Field(default=1.0, ge=0.0, le=2.0, allow_inf_nan=False)
    bgm_volume: float = Field(default=0.8, ge=0.0, le=2.0, allow_inf_nan=False)
    quality: Literal["standard", "high"] = "standard"
    mode: Literal["save", "download"] = "save"

    @model_validator(mode="after")
    def _check_total_duration(self) -> "StudioRenderRequest":
        est = 0.0
        for c in self.clips:
            if c.out_sec is not None:
                est += max(0.1, (c.out_sec - c.in_sec) / max(0.5, c.speed))
            else:
                est += c.photo_duration
        if est > MAX_STUDIO_TOTAL_SEC:
            raise ValueError(f"전체 편집 길이는 최대 {int(MAX_STUDIO_TOTAL_SEC)}초를 넘을 수 없습니다.")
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

    def __init__(self, settings: Settings, master_key: bytes) -> None:
        self.settings = settings
        self.master_key = master_key
        self._pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=2,
            thread_name_prefix="vp-studio",
        )
        self._lock = threading.Lock()
        self._jobs: dict[str, StudioJob] = {}
        self._shutdown = False

    def start(self) -> None:
        with self._lock:
            if self._shutdown:
                self._shutdown = False
                self._pool = concurrent.futures.ThreadPoolExecutor(
                    max_workers=2,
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
                and j.mode == "download"
                and j.status == "done"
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

    def _verify_media_ownership(
        self, owner_id: int, req: StudioRenderRequest
    ) -> dict[str, dict[str, Any]]:
        """Verify every referenced media_id belongs to owner_id and is not trashed."""
        needed = {c.media_id for c in req.clips} | {a.media_id for a in req.audio_clips}
        found: dict[str, dict[str, Any]] = {}
        with db_conn(self.settings.db_path) as con:
            placeholders = ",".join("?" for _ in needed)
            rows = con.execute(
                f"SELECT id, owner_id, title, mime_type, duration_sec, width, height, "
                f"video_asset_id, source_name, deleted_at "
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
        # Ensure video clips aren't audio-only
        for c in req.clips:
            mime = str(found[c.media_id].get("mime_type") or "")
            if mime.startswith("audio/"):
                raise ValueError("오디오 파일은 영상 트랙에 넣을 수 없습니다.")
        # Check actual planned duration against DB durations
        est_total = 0.0
        for c in req.clips:
            meta = found[c.media_id]
            mime = str(meta.get("mime_type") or "")
            if mime.startswith("image/"):
                est_total += c.photo_duration
            else:
                src_d = float(meta.get("duration_sec") or 0.0)
                out_s = c.out_sec if c.out_sec is not None else (src_d if src_d > 0 else 1.0)
                est_total += max(0.1, (out_s - c.in_sec) / max(0.5, c.speed))
        if est_total > MAX_STUDIO_TOTAL_SEC:
            raise ValueError(f"전체 편집 길이는 최대 {int(MAX_STUDIO_TOTAL_SEC)}초를 넘을 수 없습니다.")
        return found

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
            job = StudioJob(job_id=job_id, owner_id=owner_id, title=req.title.strip(), mode=req.mode)
            self._jobs[job_id] = job
            self._pool.submit(self._run_job, job_id, owner_id, req, media_map)
            return job.to_dict()

    def get_job(self, owner_id: int, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.owner_id != owner_id:
                raise LookupError("편집실 작업을 찾을 수 없습니다.")
            return job.to_dict()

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
            for k, v in updates.items():
                setattr(job, k, v)
            job.updated_at = time.monotonic()

    def _run_job(
        self,
        job_id: str,
        owner_id: int,
        req: StudioRenderRequest,
        media_map: dict[str, dict[str, Any]],
    ) -> None:
        self._set_job(job_id, status="running", progress=5)
        self.settings.tmp_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        work_dir = Path(tempfile.mkdtemp(dir=self.settings.tmp_dir, prefix="vp-studio-"))
        keep_work_dir = False
        written_assets: list[Path] = []
        try:
            # Decrypt each unique referenced media_id once into work_dir
            decrypted: dict[str, Path] = {}
            for mid, meta in media_map.items():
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

            clip_specs: list[dict[str, Any]] = []
            for c in req.clips:
                meta = media_map[c.media_id]
                mime = str(meta.get("mime_type") or "")
                clip_specs.append({
                    "path": str(decrypted[c.media_id]),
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
                })

            out_mp4 = work_dir / "studio_export.mp4"
            ver = render_studio_project(
                clips=clip_specs,
                audio_clips=audio_specs,
                aspect_ratio=req.aspect_ratio,
                fill_mode=req.fill_mode,
                bgm_ducking=req.bgm_ducking,
                original_volume=req.original_volume,
                bgm_volume=req.bgm_volume,
                quality=req.quality,
                work_dir=work_dir,
                out_path=out_mp4,
                threads=self.settings.ffmpeg_threads,
                on_progress=lambda pct: self._set_job(job_id, progress=pct),
            )

            if req.mode == "save":
                new_id = uuid.uuid4().hex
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
                clean_title = req.title.strip() or "편집실 프로젝트"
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
            else:
                # mode == "download": move out_mp4 into a minimal download dir and drop all decrypted sources
                dl_dir = Path(tempfile.mkdtemp(dir=self.settings.tmp_dir, prefix="vp-stdl-"))
                dl_name = sanitize_export_filename(req.title.strip() or "studio-export", ".mp4")
                dl_file = dl_dir / "export.mp4"
                shutil.move(str(out_mp4), str(dl_file))
                self._set_job(
                    job_id,
                    status="done",
                    progress=100,
                    download_dir=dl_dir,
                    download_file=dl_file,
                    download_name=dl_name,
                )
                with self._lock:
                    evicted_dirs = self._enforce_download_retention_locked(owner_id)
                for old_dir in evicted_dirs:
                    shutil.rmtree(old_dir, ignore_errors=True)
        except Exception as exc:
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
            if not keep_work_dir:
                shutil.rmtree(work_dir, ignore_errors=True)


def get_user_draft(db_path: Path, owner_id: int) -> Optional[dict[str, Any]]:
    with db_conn(db_path) as con:
        row = con.execute(
            "SELECT draft_json, updated_at FROM studio_drafts WHERE owner_id = ?",
            (owner_id,),
        ).fetchone()
    if row is None:
        return None
    try:
        data = json.loads(str(row["draft_json"]))
    except json.JSONDecodeError:
        return None
    return {"draft": data, "updated_at": str(row["updated_at"])}


def save_user_draft(db_path: Path, owner_id: int, draft: dict[str, Any]) -> dict[str, Any]:
    raw = json.dumps(draft, ensure_ascii=False, separators=(",", ":"))
    if len(raw.encode("utf-8")) > MAX_DRAFT_JSON_BYTES:
        raise ValueError("임시 저장 데이터 크기가 한도를 초과했습니다.")
    now = utc_now_iso()
    with db_conn(db_path) as con:
        con.execute(
            "INSERT INTO studio_drafts (owner_id, draft_json, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(owner_id) DO UPDATE SET draft_json = excluded.draft_json, updated_at = excluded.updated_at",
            (owner_id, raw, now),
        )
    return {"ok": True, "updated_at": now}


def delete_user_draft(db_path: Path, owner_id: int) -> None:
    with db_conn(db_path) as con:
        con.execute("DELETE FROM studio_drafts WHERE owner_id = ?", (owner_id,))

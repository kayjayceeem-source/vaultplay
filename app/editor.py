"""Non-blocking concurrent video editor, poster extractor, and SSE job manager.

Supports combinable Rotate, Trim (lossless or accurate), Flip, Crop, and Mute
operations across a dedicated ThreadPoolExecutor with real-time ffmpeg progress,
clean job cancellation, atomic Vault replacement, and zero temp file leaks.
"""

from __future__ import annotations
from .ffmpeg_bin import ffmpeg_bin

import asyncio
import concurrent.futures
import json
import time
import logging
import os
import re
import shutil
import subprocess
import threading
import uuid
from pathlib import Path
from typing import Any

from .auth import utc_now_iso
from .color_blur import is_neutral_color
from .config import Settings
from .crypto import encrypt_file
from .db import db_conn
from .editor_ffmpeg import (  # noqa: F401 - public re-exports
    CropRect,
    EditParams,
    EditQueueFull,
    FRAME_EXTRACT_SLOTS,
    NVENC_PROBE_HEIGHT,
    NVENC_PROBE_WIDTH,
    build_edit_summary as _build_edit_summary,
    build_ffmpeg_command as _build_ffmpeg_command,
    client_safe_edit_error as _client_safe_edit_error,
    compute_duration_ms as _compute_duration_ms,
    decrypt_to_file as _decrypt_to_file,
    finite as _finite,
    fmt_sec_short as _fmt_sec_short,
    normalize_ccw_deg as _normalize_ccw_deg,
    nvenc_probe_cmd as _nvenc_probe_cmd,
    detect_nvenc_available,
    extract_and_replace_poster,
    output_ext_for_edit,
    resolve_video_encoder,
    serialize_edit_job,
    validate_edit_params,
)
from .face_engine import purge_media_faces
from .ingest import (
    asset_path,
    generate_preview,
    generate_thumb,
    probe_video,
    sanitize_ingest_error,
)
from .media_timeline_cache import invalidate_media_timeline_cache
from .proxy import notify_proxy_workers, proxy_asset_id
from .quotas import serialized_quota_write
from .smart_ocr import purge_media_ocr
from .smart_cut import smart_cut_eligible, try_smart_cut
from .staging import (
    encrypted_plain_bytes,
    prepare_staging_workdir,
    release_staging_workdir,
)

logger = logging.getLogger("vaultplay.editor")



def _shift_video_start_to_zero(path: Path) -> Path:
    """Losslessly remux an MP4 so its video track starts at PTS 0. Returns the original on failure."""
    if path.suffix.lower() != ".mp4" or not path.is_file():
        return path
    fixed = path.with_name(path.stem + ".pts0.mp4")
    cmd = [
        ffmpeg_bin(), "-y", "-v", "error", "-i", str(path),
        "-map", "0", "-c", "copy",
        "-bsf:v", "setts=pts=PTS-STARTPTS:dts=DTS-STARTPTS",
        "-movflags", "+faststart", str(fixed),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180, check=False)
    except Exception:
        fixed.unlink(missing_ok=True)
        return path
    if proc.returncode != 0 or not fixed.is_file() or fixed.stat().st_size == 0:
        fixed.unlink(missing_ok=True)
        return path
    fixed.replace(path)
    return path


class EditWorker:
    """Dedicated concurrent video editing worker pool with cancellation and SSE events."""

    def __init__(self, settings: Settings, master_key: bytes, thumb_cache: Any = None, warmup_cache: Any = None) -> None:
        self.settings = settings
        self.master_key = master_key
        self.thumb_cache = thumb_cache
        self.warmup_cache = warmup_cache
        self.ai_engine: Any = None
        self.semantic_service: Any = None
        self._pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=max(1, settings.edit_workers),
            thread_name_prefix="vp-edit",
        )
        self._lock = threading.Lock()
        self._futures: dict[str, concurrent.futures.Future[None]] = {}
        self._procs: dict[str, subprocess.Popen[str]] = {}
        self._canceled: set[str] = set()
        self._shutdown = False
        # owner_id -> set of (asyncio.AbstractEventLoop, asyncio.Queue)
        self._subscribers: dict[int, set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]]] = {}

    def start(self) -> None:
        # Jobs left queued/running by a previous process can never finish; mark
        # them failed so they neither linger in the tray nor count toward the cap.
        with db_conn(self.settings.db_path) as con:
            con.execute(
                "UPDATE edit_jobs SET status = 'failed', error = ?, updated_at = ? "
                "WHERE status IN ('queued', 'running')",
                ("서버 재시작으로 중단됨", utc_now_iso()),
            )
        with self._lock:
            if self._shutdown:
                self._shutdown = False
                self._pool = concurrent.futures.ThreadPoolExecutor(
                    max_workers=max(1, self.settings.edit_workers),
                    thread_name_prefix="vp-edit",
                )

    def stop(self) -> None:
        with self._lock:
            self._shutdown = True
            procs = list(self._procs.values())
            for jid in list(self._futures):
                self._canceled.add(jid)
        for proc in procs:
            try:
                proc.terminate()
            except OSError:
                pass
        self._pool.shutdown(wait=True, cancel_futures=True)
        # Wake any open SSE streams so uvicorn shuts down immediately.
        with self._lock:
            subs = [item for group in self._subscribers.values() for item in group]
            self._subscribers.clear()
        for loop, q in subs:
            try:
                loop.call_soon_threadsafe(q.put_nowait, {"type": "shutdown"})
            except RuntimeError:
                pass

    def subscribe(self, owner_id: int) -> tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]:
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=64)
        with self._lock:
            self._subscribers.setdefault(owner_id, set()).add((loop, q))
        return loop, q

    def unsubscribe(
        self,
        owner_id: int,
        sub: tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]],
    ) -> None:
        with self._lock:
            group = self._subscribers.get(owner_id)
            if group is not None:
                group.discard(sub)
                if not group:
                    self._subscribers.pop(owner_id, None)

    def _notify(self, owner_id: int, job_dict: dict[str, Any]) -> None:
        with self._lock:
            targets = list(self._subscribers.get(owner_id, ()))
        for loop, q in targets:
            def _push(queue=q, item=job_dict) -> None:
                try:
                    queue.put_nowait({"type": "job", "job": item})
                except asyncio.QueueFull:
                    try:
                        queue.get_nowait()
                        queue.put_nowait({"type": "job", "job": item})
                    except Exception:
                        pass
            try:
                loop.call_soon_threadsafe(_push)
            except RuntimeError:
                pass

    def _fetch_job_dict(self, job_id: str, owner_id: int) -> dict[str, Any] | None:
        with db_conn(self.settings.db_path) as con:
            row = con.execute(
                "SELECT j.*, ms.title AS source_title, mr.title AS result_title "
                "FROM edit_jobs j "
                "LEFT JOIN media_items ms ON ms.id = j.source_media_id "
                "LEFT JOIN media_items mr ON mr.id = j.result_media_id "
                "WHERE j.id = ? AND j.owner_id = ?",
                (job_id, owner_id),
            ).fetchone()
        return serialize_edit_job(row) if row else None

    def list_jobs(self, owner_id: int, limit: int = 30) -> list[dict[str, Any]]:
        with db_conn(self.settings.db_path) as con:
            rows = con.execute(
                "SELECT j.*, ms.title AS source_title, mr.title AS result_title "
                "FROM edit_jobs j "
                "LEFT JOIN media_items ms ON ms.id = j.source_media_id "
                "LEFT JOIN media_items mr ON mr.id = j.result_media_id "
                "WHERE j.owner_id = ? "
                "ORDER BY j.updated_at DESC, j.created_at DESC LIMIT ?",
                (owner_id, limit),
            ).fetchall()
        return [serialize_edit_job(r) for r in rows]

    def has_active_jobs(self, owner_id: int) -> bool:
        with db_conn(self.settings.db_path) as con:
            row = con.execute(
                "SELECT 1 FROM edit_jobs "
                "WHERE owner_id = ? AND status IN ('queued', 'running') LIMIT 1",
                (owner_id,),
            ).fetchone()
        return row is not None

    def submit_job(self, owner_id: int, media_id: str, raw_params: dict[str, Any]) -> dict[str, Any]:
        """Validate params, create queued edit_jobs row, and dispatch to worker pool."""
        with db_conn(self.settings.db_path) as con:
            src = con.execute(
                "SELECT id, title, duration_sec FROM media_items "
                "WHERE id = ? AND owner_id = ? AND deleted_at IS NULL",
                (media_id, owner_id),
            ).fetchone()
        if src is None:
            raise LookupError("미디어를 찾을 수 없습니다.")

        params = validate_edit_params(raw_params, float(src["duration_sec"] or 0.0))
        job_id = uuid.uuid4().hex
        now = utc_now_iso()
        # L1: enforce the per-user active+queued cap and insert in one critical
        # section so concurrent submissions cannot slip past the limit.
        with self._lock, db_conn(self.settings.db_path) as con:
            active = con.execute(
                "SELECT COUNT(*) FROM edit_jobs "
                "WHERE owner_id = ? AND status IN ('queued', 'running')",
                (owner_id,),
            ).fetchone()[0]
            if int(active) >= self.settings.max_user_edit_jobs:
                raise EditQueueFull(
                    f"진행 중인 편집 작업이 너무 많습니다 (최대 {self.settings.max_user_edit_jobs}개). "
                    "작업이 끝난 뒤 다시 시도해 주세요."
                )
            con.execute(
                "INSERT INTO edit_jobs "
                "(id, owner_id, source_media_id, result_media_id, save_mode, params_json, "
                " status, progress, error, created_at, updated_at) "
                "VALUES (?, ?, ?, NULL, ?, ?, 'queued', 0, '', ?, ?)",
                (
                    job_id,
                    owner_id,
                    media_id,
                    params.save_mode,
                    json.dumps(params.to_dict(), ensure_ascii=False),
                    now,
                    now,
                ),
            )

        job_dict = self._fetch_job_dict(job_id, owner_id)
        assert job_dict is not None
        self._notify(owner_id, job_dict)

        with self._lock:
            fut = self._pool.submit(self._run_job, job_id, owner_id, media_id, params)
            self._futures[job_id] = fut
        return job_dict

    def retry_job(self, owner_id: int, job_id: str) -> dict[str, Any]:
        """Re-queue a failed or canceled edit job from its stored parameters.

        Raises LookupError (unknown job / source gone), ValueError (job is
        queued, running, or done, or stored params invalid), EditQueueFull.
        """
        with db_conn(self.settings.db_path) as con:
            row = con.execute(
                "SELECT id, status, source_media_id, params_json FROM edit_jobs "
                "WHERE id = ? AND owner_id = ?",
                (job_id, owner_id),
            ).fetchone()
        if row is None:
            raise LookupError("편집 작업을 찾을 수 없습니다.")
        status = str(row["status"])
        if status not in ("failed", "canceled"):
            raise ValueError("실패하거나 취소된 작업만 다시 시도할 수 있습니다.")
        source_media_id = row["source_media_id"]
        if not source_media_id:
            raise LookupError("원본 영상이 삭제되어 다시 시도할 수 없습니다.")
        with db_conn(self.settings.db_path) as con:
            src = con.execute(
                "SELECT duration_sec FROM media_items "
                "WHERE id = ? AND owner_id = ? AND deleted_at IS NULL",
                (str(source_media_id), owner_id),
            ).fetchone()
        if src is None:
            raise LookupError("원본 영상이 삭제되어 다시 시도할 수 없습니다.")
        try:
            raw = json.loads(str(row["params_json"] or "{}"))
        except json.JSONDecodeError as exc:
            raise ValueError("저장된 편집 설정을 읽을 수 없습니다.") from exc
        params = validate_edit_params(raw, float(src["duration_sec"] or 0.0))

        now = utc_now_iso()
        with self._lock, db_conn(self.settings.db_path) as con:
            active = con.execute(
                "SELECT COUNT(*) FROM edit_jobs "
                "WHERE owner_id = ? AND status IN ('queued', 'running')",
                (owner_id,),
            ).fetchone()[0]
            if int(active) >= self.settings.max_user_edit_jobs:
                raise EditQueueFull(
                    f"진행 중인 편집 작업이 너무 많습니다 (최대 {self.settings.max_user_edit_jobs}개). "
                    "작업이 끝난 뒤 다시 시도해 주세요."
                )
            # Guard against a concurrent retry of the same job.
            cur = con.execute(
                "UPDATE edit_jobs SET status = 'queued', progress = 0, error = '', "
                "result_media_id = NULL, updated_at = ? "
                "WHERE id = ? AND owner_id = ? AND status IN ('failed', 'canceled')",
                (now, job_id, owner_id),
            )
            if cur.rowcount == 0:
                raise ValueError("이미 다시 시도 중인 작업입니다.")
            self._canceled.discard(job_id)

        job_dict = self._fetch_job_dict(job_id, owner_id)
        assert job_dict is not None
        self._notify(owner_id, job_dict)
        with self._lock:
            fut = self._pool.submit(self._run_job, job_id, owner_id, str(source_media_id), params)
            self._futures[job_id] = fut
        return job_dict

    def cancel_job(self, owner_id: int, job_id: str) -> dict[str, Any]:
        """Cancel a queued or running edit job cleanly."""
        with db_conn(self.settings.db_path) as con:
            row = con.execute(
                "SELECT id, status FROM edit_jobs WHERE id = ? AND owner_id = ?",
                (job_id, owner_id),
            ).fetchone()
        if row is None:
            raise LookupError("편집 작업을 찾을 수 없습니다.")

        status = str(row["status"])
        if status in ("done", "failed", "canceled"):
            job_dict = self._fetch_job_dict(job_id, owner_id)
            assert job_dict is not None
            return job_dict

        with self._lock:
            self._canceled.add(job_id)
            fut = self._futures.get(job_id)
            proc = self._procs.get(job_id)

        if fut is not None and fut.cancel():
            self._update_job(job_id, owner_id, status="canceled", error="사용자가 취소함")
            job_dict = self._fetch_job_dict(job_id, owner_id)
            assert job_dict is not None
            return job_dict

        if proc is not None:
            try:
                proc.terminate()
            except OSError:
                pass
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass

        self._update_job(job_id, owner_id, status="canceled", error="사용자가 취소함")
        job_dict = self._fetch_job_dict(job_id, owner_id)
        assert job_dict is not None
        return job_dict

    def _is_canceled(self, job_id: str) -> bool:
        with self._lock:
            return self._shutdown or job_id in self._canceled

    def _update_job(
        self,
        job_id: str,
        owner_id: int,
        *,
        status: str | None = None,
        progress: int | None = None,
        result_media_id: str | None = None,
        error: str | None = None,
        duration_ms: int | None = None,
    ) -> None:
        sets = ["updated_at = ?"]
        vals: list[Any] = [utc_now_iso()]
        if status is not None:
            sets.append("status = ?")
            vals.append(status)
        if progress is not None:
            sets.append("progress = ?")
            vals.append(max(0, min(100, int(progress))))
        if result_media_id is not None:
            sets.append("result_media_id = ?")
            vals.append(result_media_id)
        if error is not None:
            sets.append("error = ?")
            vals.append(sanitize_ingest_error(error)[:400])
        if duration_ms is not None:
            sets.append("duration_ms = ?")
            vals.append(max(0, int(duration_ms)))
        vals.extend([job_id, owner_id])
        with db_conn(self.settings.db_path) as con:
            con.execute(
                f"UPDATE edit_jobs SET {', '.join(sets)} WHERE id = ? AND owner_id = ?",
                vals,
            )
        job_dict = self._fetch_job_dict(job_id, owner_id)
        if job_dict is not None:
            self._notify(owner_id, job_dict)

    def _run_job(
        self,
        job_id: str,
        owner_id: int,
        source_media_id: str,
        params: EditParams,
    ) -> None:

        from .adaptive_controller import slot as _kp_slot
        with _kp_slot("edit", interactive=True):
                # Size the work directory from the encrypted source instead of a fixed 64 MiB guess.
                # Input + output + preview can be several times the source, so reserve 3x plaintext.
                source_need = 64 * 1024 * 1024
                try:
                    with db_conn(self.settings.db_path) as con:
                        size_row = con.execute(
                            "SELECT video_asset_id, plain_size FROM media_items WHERE id = ? AND owner_id = ?",
                            (source_media_id, owner_id),
                        ).fetchone()
                    if size_row is not None:
                        plain = int(size_row["plain_size"] or 0)
                        if plain <= 0:
                            from .media_store import asset_path as _asset_path
                            plain = encrypted_plain_bytes(_asset_path(self.settings.vault_dir, str(size_row["video_asset_id"])))
                        source_need = max(plain * 3, 8 * 1024 * 1024)
                except Exception:
                    source_need = 64 * 1024 * 1024
                tmpdir_path, _edit_token = prepare_staging_workdir(self.settings.tmp_dir, source_need, "vp-edit-")
                tmpdir = str(tmpdir_path)
                written_assets: list[Path] = []
                job_t0 = time.perf_counter()
                def _elapsed_ms() -> int:
                    return max(0, int(round((time.perf_counter() - job_t0) * 1000)))
                try:
                    if self._is_canceled(job_id):
                        self._update_job(job_id, owner_id, status="canceled", error="사용자가 취소함")
                        return

                    self._update_job(job_id, owner_id, status="running", progress=2)

                    with db_conn(self.settings.db_path) as con:
                        src = con.execute(
                            "SELECT * FROM media_items "
                            "WHERE id = ? AND owner_id = ? AND deleted_at IS NULL",
                            (source_media_id, owner_id),
                        ).fetchone()
                    if src is None:
                        raise RuntimeError("원본 영상을 찾을 수 없습니다.")

                    src_ext = Path(str(src["source_name"] or "video.mp4")).suffix.lower() or ".mp4"
                    if src_ext not in (".mp4", ".mov", ".m4v", ".mkv", ".webm"):
                        src_ext = ".mp4"
                    # Container safety: re-encoded output is always .mp4 (H.264/AAC cannot go into .webm).
                    out_ext = output_ext_for_edit(src_ext, params)

                    tmp_root = Path(tmpdir)
                    plain_in = tmp_root / f"in{src_ext}"
                    plain_out = tmp_root / f"out{out_ext}"
                    thumb_out = tmp_root / "thumb.jpg"
                    preview_out = tmp_root / "preview.mp4"

                    enc_src = asset_path(self.settings.vault_dir, str(src["video_asset_id"]))
                    _decrypt_to_file(
                        enc_src, plain_in, self.master_key, owner_id, str(src["video_asset_id"])
                    )
                    if self._is_canceled(job_id):
                        self._update_job(job_id, owner_id, status="canceled", error="사용자가 취소함")
                        return

                    src_probe = probe_video(plain_in)
                    target_dur = src_probe.duration_sec
                    if params.segments:
                        target_dur = max(0.1, sum(e - s for s, e in params.segments))
                    elif params.trim_start is not None and params.trim_end is not None:
                        target_dur = max(0.1, params.trim_end - params.trim_start)

                    self._update_job(job_id, owner_id, progress=8)
                    chosen_enc = resolve_video_encoder(self.settings.ffmpeg_encoder)

                    # v1.3.0 M2C: Multi-segment cut (LosslessCut-style -c copy + safe concat list.txt, or accurate re-encode)
                    multi_seg_done = False
                    if params.segments:
                        has_visual_fx = (
                            params.flip_h
                            or params.flip_v
                            or params.crop is not None
                            or params.rotate != 0
                            or (params.color is not None and not is_neutral_color(params.color))
                            or bool(params.timed_blurs)
                            or params.quality != "original"
                        )
                        work_res = tmp_root.resolve()
                        seg_dir = (tmp_root / "segments").resolve()
                        if not seg_dir.is_relative_to(work_res):
                            raise RuntimeError("안전하지 않은 작업 디렉터리입니다.")
                        seg_dir.mkdir(parents=True, exist_ok=True)
                        os.chmod(seg_dir, 0o700)

                        lossless_copy_failed = False
                        _src_is_h264 = (src_probe.codec or "").lower() in ("h264", "avc", "avc1")
                        if params.trim_mode == "lossless" and not has_visual_fx and not _src_is_h264:
                            lossless_copy_failed = True
                        elif params.trim_mode == "lossless" and not has_visual_fx:
                            seg_names: list[str] = []
                            for s_idx, (ss, ee) in enumerate(params.segments):
                                if self._is_canceled(job_id):
                                    self._update_job(job_id, owner_id, status="canceled", error="사용자가 취소함")
                                    return
                                safe_name = f"seg_{s_idx:03d}{out_ext}"
                                seg_path = (seg_dir / safe_name).resolve()
                                if not seg_path.is_relative_to(seg_dir):
                                    raise RuntimeError("안전하지 않은 임시 세그먼트 경로입니다.")
                                seg_cmd = [
                                    ffmpeg_bin(), "-y", "-v", "error",
                                    "-ss", f"{ss:.3f}", "-to", f"{ee:.3f}",
                                    "-i", str(plain_in),
                                    "-map", "0:v:0",
                                ]
                                if params.mute:
                                    seg_cmd.append("-an")
                                else:
                                    seg_cmd.extend(["-map", "0:a?", "-c:a", "copy"])
                                seg_cmd.extend(["-c:v", "copy", "-avoid_negative_ts", "make_zero", str(seg_path)])
                                proc_s = subprocess.run(seg_cmd, capture_output=True, text=True, timeout=120, check=False)
                                if proc_s.returncode != 0 or not seg_path.is_file() or seg_path.stat().st_size == 0:
                                    lossless_copy_failed = True
                                    break
                                seg_names.append(safe_name)

                            if len(seg_names) == 1:
                                shutil.move(str(seg_dir / seg_names[0]), str(plain_out))
                            else:
                                list_file = (seg_dir / "list.txt").resolve()
                                if not list_file.is_relative_to(seg_dir):
                                    raise RuntimeError("안전하지 않은 concat 목록 경로입니다.")
                                list_file.write_text(
                                    "".join(f"file '{name}'\n" for name in seg_names),
                                    encoding="utf-8",
                                )
                                cat_cmd = [
                                    ffmpeg_bin(), "-y", "-v", "error",
                                    "-f", "concat", "-safe", "0",
                                    "-i", str(list_file),
                                    "-c", "copy",
                                    "-movflags", "+faststart",
                                    str(plain_out),
                                ]
                                proc_c = subprocess.run(cat_cmd, cwd=str(seg_dir), capture_output=True, text=True, timeout=180, check=False)
                                if proc_c.returncode != 0 or not plain_out.is_file() or plain_out.stat().st_size == 0:
                                    lossless_copy_failed = True
                            if not lossless_copy_failed:
                                multi_seg_done = True
                        if lossless_copy_failed:
                            logger.warning("Lossless multi-segment copy failed for job %s; falling back to MP4 re-encode", job_id)
                            plain_out.unlink(missing_ok=True)
                            out_ext = ".mp4"
                            plain_out = tmp_root / "out.mp4"
                            shutil.rmtree(seg_dir, ignore_errors=True)
                            seg_dir.mkdir(parents=True, exist_ok=True)
                            os.chmod(seg_dir, 0o700)
                        if not multi_seg_done:
                            seg_names_acc: list[str] = []
                            for s_idx, (ss, ee) in enumerate(params.segments):
                                if self._is_canceled(job_id):
                                    self._update_job(job_id, owner_id, status="canceled", error="사용자가 취소함")
                                    return
                                safe_name = f"seg_{s_idx:03d}{out_ext}"
                                seg_path = (seg_dir / safe_name).resolve()
                                if not seg_path.is_relative_to(seg_dir):
                                    raise RuntimeError("안전하지 않은 임시 세그먼트 경로입니다.")
                                sub_params = EditParams(
                                    rotate=params.rotate,
                                    trim_start=ss,
                                    trim_end=ee,
                                    trim_mode="accurate",
                                    flip_h=params.flip_h,
                                    flip_v=params.flip_v,
                                    crop=params.crop,
                                    mute=params.mute,
                                    save_mode=params.save_mode,
                                    title=params.title,
                                    quality=params.quality,
                                    color=params.color,
                                    timed_blurs=params.timed_blurs,
                                )
                                s_cmd, _ = _build_ffmpeg_command(
                                    plain_in, seg_path, sub_params, src_probe.rotation,
                                    self.settings.ffmpeg_threads, encoder="libx264", src_codec=src_probe.codec,
                                )
                                proc_s = subprocess.run(s_cmd, capture_output=True, text=True, timeout=180, check=False)
                                if proc_s.returncode != 0 or not seg_path.is_file() or seg_path.stat().st_size == 0:
                                    raise RuntimeError(f"구간 인코딩 실패: {(proc_s.stderr or '').strip()[:200]}")
                                seg_names_acc.append(safe_name)
                            if len(seg_names_acc) == 1:
                                shutil.move(str(seg_dir / seg_names_acc[0]), str(plain_out))
                            else:
                                list_file = (seg_dir / "list.txt").resolve()
                                if not list_file.is_relative_to(seg_dir):
                                    raise RuntimeError("안전하지 않은 concat 목록 경로입니다.")
                                list_file.write_text(
                                    "".join(f"file '{name}'\n" for name in seg_names_acc),
                                    encoding="utf-8",
                                )
                                cat_cmd = [
                                    ffmpeg_bin(), "-y", "-v", "error",
                                    "-f", "concat", "-safe", "0",
                                    "-i", str(list_file),
                                    "-c", "copy",
                                    "-movflags", "+faststart",
                                    str(plain_out),
                                ]
                                proc_c = subprocess.run(cat_cmd, cwd=str(seg_dir), capture_output=True, text=True, timeout=180, check=False)
                                if proc_c.returncode != 0 or not plain_out.is_file() or plain_out.stat().st_size == 0:
                                    raise RuntimeError(f"구간 병합 실패: {(proc_c.stderr or '').strip()[:200]}")
                            multi_seg_done = True

                    stream_copy_attempted = False
                    if (
                        not multi_seg_done
                        and smart_cut_eligible(params, src_probe.codec)
                        and try_smart_cut(
                            plain_in,
                            plain_out,
                            params,
                            ffmpeg_threads=self.settings.ffmpeg_threads,
                            timeout=max(1, self.settings.ffmpeg_timeout_sec),
                        )
                    ):
                        # Accurate trim, but only the boundary GOPs were re-encoded.
                        multi_seg_done = True
                    if not multi_seg_done:
                        cmd, used_nvenc = _build_ffmpeg_command(
                            plain_in,
                            plain_out,
                            params,
                            src_probe.rotation,
                            self.settings.ffmpeg_threads,
                            encoder=chosen_enc,
                            src_codec=src_probe.codec,
                        )
                        stream_copy_attempted = "-c:v" in cmd and cmd[cmd.index("-c:v") + 1] == "copy"
                    else:
                        cmd, used_nvenc = [], False

                    def _run_ffmpeg_once(command: list[str]) -> tuple[int, str]:
                        proc = subprocess.Popen(
                            command,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            text=True,
                        )
                        with self._lock:
                            self._procs[job_id] = proc
                        last_pct = 8
                        # L1: overall wall-clock limit. A watchdog kills ffmpeg even when it
                        # stops emitting progress, which unblocks the stdout read below.
                        timed_out = threading.Event()

                        def _kill_on_timeout() -> None:
                            timed_out.set()
                            try:
                                proc.kill()
                            except OSError:
                                pass

                        watchdog = threading.Timer(
                            max(1, self.settings.ffmpeg_timeout_sec), _kill_on_timeout
                        )
                        watchdog.daemon = True
                        watchdog.start()
                        try:
                            assert proc.stdout is not None
                            for line in proc.stdout:
                                if self._is_canceled(job_id):
                                    try:
                                        proc.terminate()
                                    except OSError:
                                        pass
                                    break
                                line = line.strip()
                                if line.startswith("out_time_us="):
                                    raw_us = line.split("=", 1)[1].strip()
                                    if raw_us.isdigit() and target_dur > 0:
                                        cur_sec = int(raw_us) / 1_000_000.0
                                        pct = min(88, max(10, int(10 + (cur_sec / target_dur) * 78)))
                                        if pct - last_pct >= 4:
                                            last_pct = pct
                                            self._update_job(job_id, owner_id, progress=pct)
                            try:
                                _, err_txt = proc.communicate(timeout=30)
                            except subprocess.TimeoutExpired:
                                proc.kill()
                                _, err_txt = proc.communicate()
                            if timed_out.is_set():
                                raise RuntimeError(
                                    f"ffmpeg 편집 시간 초과 ({self.settings.ffmpeg_timeout_sec}초)"
                                )
                            return proc.returncode, err_txt or ""
                        finally:
                            watchdog.cancel()
                            if proc.poll() is None:
                                try:
                                    proc.kill()
                                except OSError:
                                    pass
                            with self._lock:
                                self._procs.pop(job_id, None)

                    if multi_seg_done:
                        rc, stderr_text = 0, ""
                    else:
                        rc, stderr_text = _run_ffmpeg_once(cmd)
                    # v1.6.0: Also catch lossless-cut keyframe collapse (e.g. 1-3s trim collapsing to 0-0.2s)
                    _copy_collapsed = False
                    if (
                        rc == 0
                        and not multi_seg_done
                        and stream_copy_attempted
                        and plain_out.exists()
                        and plain_out.stat().st_size > 0
                        and params.trim_start is not None
                        and params.trim_end is not None
                    ):
                        try:
                            _cp_probe = probe_video(plain_out)
                            _exp_dur = max(0.1, float(params.trim_end) - float(params.trim_start))
                            if _cp_probe.duration_sec < max(0.2, _exp_dur * 0.5):
                                _copy_collapsed = True
                                logger.warning(
                                    "Lossless stream-copy collapsed duration (%.2fs < %.2fs) for job %s; falling back to H.264 MP4 re-encode",
                                    _cp_probe.duration_sec, _exp_dur, job_id,
                                )
                        except Exception:
                            _copy_collapsed = True

                    if (
                        (rc != 0 or _copy_collapsed)
                        and not multi_seg_done
                        and stream_copy_attempted
                        and not self._is_canceled(job_id)
                    ):
                        logger.warning("Lossless stream-copy failed/collapsed for job %s; falling back to MP4 re-encode", job_id)
                        plain_out.unlink(missing_ok=True)
                        out_ext = ".mp4"
                        plain_out = tmp_root / "out.mp4"
                        fb_cmd, used_nvenc = _build_ffmpeg_command(
                            plain_in,
                            plain_out,
                            params,
                            src_probe.rotation,
                            self.settings.ffmpeg_threads,
                            encoder=chosen_enc,
                            src_codec=src_probe.codec,
                            force_reencode=True,
                        )
                        rc, stderr_text = _run_ffmpeg_once(fb_cmd)
                    if rc != 0 and used_nvenc and not self._is_canceled(job_id):
                        logger.warning("NVENC encode failed for job %s; falling back to libx264", job_id)
                        plain_out.unlink(missing_ok=True)
                        fb_cmd, _ = _build_ffmpeg_command(
                            plain_in,
                            plain_out,
                            params,
                            src_probe.rotation,
                            self.settings.ffmpeg_threads,
                            encoder="libx264",
                            src_codec=src_probe.codec,
                            force_reencode=(stream_copy_attempted or _copy_collapsed),
                        )
                        rc, stderr_text = _run_ffmpeg_once(fb_cmd)

                    if self._is_canceled(job_id):
                        self._update_job(job_id, owner_id, status="canceled", error="사용자가 취소함")
                        return

                    if rc != 0 or not plain_out.exists() or plain_out.stat().st_size == 0:
                        err = stderr_text.strip()[:300]
                        raise RuntimeError(f"ffmpeg 편집 실패: {err or 'unknown error'}")

                    self._update_job(job_id, owner_id, progress=90)
                    # B-frames stay enabled (Kaycee 2026-12-28), but the MP4 muxer then starts the
                    # video track ~2 frames late, which shows as an initial freeze. A stream-copy
                    # remux that shifts video timestamps back to 0 removes that offset losslessly.
                    plain_out = _shift_video_start_to_zero(plain_out)
                    out_probe = probe_video(plain_out)
                    try:
                        _src_sz = plain_in.stat().st_size
                        _out_sz = plain_out.stat().st_size
                        _px_r = (float(params.crop.w) * float(params.crop.h)) if params.crop is not None else 1.0
                        if _src_sz > 0 and _out_sz > _src_sz * max(0.1, _px_r) * 1.3:
                            logger.warning(
                                "video edit output size (%.2fMB) exceeded 1.3x scaled source (%.2fMB * %.2f) job=%s",
                                _out_sz / 1_048_576.0, _src_sz / 1_048_576.0, _px_r, job_id,
                            )
                    except Exception:
                        pass
                    if out_probe.duration_sec <= 0:
                        raise RuntimeError('편집 결과 영상 길이가 0초입니다.')
                    out_size = plain_out.stat().st_size

                    generate_thumb(
                        plain_out, thumb_out, out_probe.duration_sec,
                        threads=self.settings.ffmpeg_threads,
                    )
                    generate_preview(
                        plain_out, preview_out, out_probe.duration_sec,
                        threads=self.settings.ffmpeg_threads,
                    )
                    if self._is_canceled(job_id):
                        self._update_job(job_id, owner_id, status="canceled", error="사용자가 취소함")
                        return

                    self._update_job(job_id, owner_id, progress=95)
                    new_video_aid = f"vid_{uuid.uuid4().hex}"
                    new_thumb_aid = f"thb_{uuid.uuid4().hex}"
                    new_preview_aid = f"prv_{uuid.uuid4().hex}"

                    vault_dir = self.settings.vault_dir
                    vault_dir.mkdir(parents=True, exist_ok=True)
                    vid_dst = asset_path(vault_dir, new_video_aid)
                    thb_dst = asset_path(vault_dir, new_thumb_aid)
                    prv_dst = asset_path(vault_dir, new_preview_aid)

                    encrypt_file(plain_out, vid_dst, self.master_key, owner_id, new_video_aid)
                    written_assets.append(vid_dst)
                    encrypt_file(thumb_out, thb_dst, self.master_key, owner_id, new_thumb_aid)
                    written_assets.append(thb_dst)
                    encrypt_file(preview_out, prv_dst, self.master_key, owner_id, new_preview_aid)
                    written_assets.append(prv_dst)

                    now = utc_now_iso()
                    mime_type = "video/mp4" if out_ext == ".mp4" else ("video/webm" if out_ext == ".webm" else str(src["mime_type"]))
                    old_assets_to_unlink: list[Path] = []
                    old_asset_ids_to_unlink: list[str] = []
                    old_preview_cache_paths: list[Path] = []

                    if params.save_mode == "copy":
                        new_media_id = uuid.uuid4().hex
                        clean_title = re.sub(r"(?:\s*\(편집본?\))+$", "", str(src["title"] or "").strip())
                        new_title = params.title or f"{clean_title} (편집)"
                        clean_stem = re.sub(r"(?:_edited)+$", "", Path(str(src["source_name"] or "video")).stem)
                        new_source_name = f"{clean_stem}_edited{out_ext}"
                        with serialized_quota_write(self.settings.db_path, owner_id, out_size) as con:
                            con.execute(
                                "INSERT INTO media_items "
                                "(id, owner_id, title, channel, description, duration_sec, width, height, "
                                " fps, codec, mime_type, plain_size, video_asset_id, thumb_asset_id, "
                                " preview_asset_id, source_name, source_sha256, parent_media_id, "
                                " edited_at, deleted_at, favorite, created_at, ingested_at, preview_summary) "
                                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, NULL, 0, ?, ?, 1)",
                                (
                                    new_media_id,
                                    owner_id,
                                    new_title[:240],
                                    str(src["channel"]),
                                    str(src["description"]),
                                    out_probe.duration_sec,
                                    out_probe.width,
                                    out_probe.height,
                                    out_probe.fps,
                                    out_probe.codec,
                                    mime_type,
                                    out_size,
                                    new_video_aid,
                                    new_thumb_aid,
                                    new_preview_aid,
                                    new_source_name,
                                    source_media_id,
                                    now,
                                    now,
                                    now,
                                ),
                            )
                        result_media_id = new_media_id
                    else:
                        # Atomic replace: preserve original source_sha256 and mark edited_at!
                        old_asset_ids_to_unlink = [
                            str(src["video_asset_id"]),
                            str(src["thumb_asset_id"]),
                            str(src["preview_asset_id"]),
                        ]
                        old_assets_to_unlink = []
                        # The streaming proxy was made from the old original; drop it and
                        # let the background proxy worker rebuild from the new content.
                        old_proxy_aid = proxy_asset_id(src["proxy_relpath"] if "proxy_relpath" in src.keys() else None)
                        if old_proxy_aid:
                            old_asset_ids_to_unlink.append(str(old_proxy_aid))
                        # v0.2.3 cached HD / upgraded-sm previews are keyed by the old preview id.
                        from .preview_hd import preview_cache_paths
                        old_preview_cache_paths = preview_cache_paths(vault_dir, str(src["preview_asset_id"]))
                        with db_conn(self.settings.db_path) as con:
                            cur = con.execute(
                                "UPDATE media_items SET "
                                "duration_sec = ?, width = ?, height = ?, fps = ?, codec = ?, "
                                "mime_type = ?, plain_size = ?, video_asset_id = ?, "
                                "thumb_asset_id = ?, preview_asset_id = ?, edited_at = ?, "
                                "source_name = ?, "
                                "proxy_relpath = NULL, proxy_size_bytes = NULL, preview_summary = 1 "
                                "WHERE id = ? AND owner_id = ? AND deleted_at IS NULL",
                                (
                                    out_probe.duration_sec,
                                    out_probe.width,
                                    out_probe.height,
                                    out_probe.fps,
                                    out_probe.codec,
                                    mime_type,
                                    out_size,
                                    new_video_aid,
                                    new_thumb_aid,
                                    new_preview_aid,
                                    now,
                                    f"{Path(str(src['source_name'] or 'video')).stem}{out_ext}",
                                    source_media_id,
                                    owner_id,
                                ),
                            )
                            if cur.rowcount == 0:
                                raise RuntimeError("원본 영상이 삭제되어 덮어쓸 수 없습니다.")
                        if self.thumb_cache is not None:
                            old_thumb_aid = str(src["thumb_asset_id"] or "")
                            if old_thumb_aid and old_thumb_aid != new_thumb_aid:
                                self.thumb_cache.evict_asset(owner_id, old_thumb_aid)
                        # L1: drop stale decrypted plaintext / pre-rendered segments of the replaced original.
                        if self.warmup_cache is not None:
                            self.warmup_cache.invalidate_media(source_media_id, owner_id)
                        invalidate_media_timeline_cache(self.settings.vault_dir, owner_id, source_media_id)
                        if self.ai_engine is not None:
                            self.ai_engine.purge_media(owner_id, source_media_id)
                        else:
                            purge_media_ocr(self.settings.db_path, owner_id, source_media_id)
                            purge_media_faces(self.settings.db_path, self.settings.vault_dir, owner_id, source_media_id)
                            with db_conn(self.settings.db_path) as con_kf:
                                con_kf.execute(
                                    "DELETE FROM media_keyframes WHERE media_id = ? AND owner_id = ?",
                                    (source_media_id, int(owner_id)),
                                )
                        if self.semantic_service is not None:
                            self.semantic_service.remove_media(owner_id, source_media_id)
                        result_media_id = source_media_id

                    # Commit succeeded; clear written_assets list so finally/except won't delete live files.
                    written_assets.clear()
                    notify_proxy_workers(result_media_id)  # proactive single-pass prep for edited output
                    from .ai_search import notify_ai_media_changed  # lazy: ai_search imports ingest
                    notify_ai_media_changed(owner_id)

                    for old_p in old_assets_to_unlink:
                        try:
                            old_p.unlink(missing_ok=True)
                        except OSError:
                            pass
                    # v1.6.2 N1: legacy compressed copies may share thumb/preview assets; keep files another row uses.
                    if old_asset_ids_to_unlink:
                        from .asset_refs import asset_is_referenced, unlink_unreferenced_assets
                        with db_conn(self.settings.db_path) as con:
                            unlink_unreferenced_assets(con, vault_dir, old_asset_ids_to_unlink)
                            old_preview_aid = str(src["preview_asset_id"])
                            preview_still_used = asset_is_referenced(con, old_preview_aid)
                        if not preview_still_used:
                            for cached in old_preview_cache_paths:
                                cached.unlink(missing_ok=True)

                    self._update_job(
                        job_id,
                        owner_id,
                        status="done",
                        progress=100,
                        result_media_id=result_media_id,
                        error="",
                        duration_ms=_elapsed_ms(),
                    )
                    logger.info(
                        "Edit job %s completed (%s): %s -> %s",
                        job_id, params.save_mode, source_media_id, result_media_id,
                    )

                except Exception as exc:
                    for p in written_assets:
                        try:
                            p.unlink(missing_ok=True)
                        except OSError:
                            pass
                    if self._is_canceled(job_id):
                        self._update_job(job_id, owner_id, status="canceled", error="사용자가 취소함", duration_ms=_elapsed_ms())
                    else:
                        logger.warning("Edit job %s failed: %s", job_id, exc)
                        self._update_job(job_id, owner_id, status="failed", error=_client_safe_edit_error(exc), duration_ms=_elapsed_ms())
                finally:
                    shutil.rmtree(tmpdir, ignore_errors=True)
                    release_staging_workdir(_edit_token)
                    with self._lock:
                        self._futures.pop(job_id, None)
                        self._canceled.discard(job_id)


from .hooks import register_hook as _register_hook
_register_hook("get_resolve_video_encoder", lambda: resolve_video_encoder)

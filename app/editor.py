"""Non-blocking concurrent video editor, poster extractor, and SSE job manager.

Supports combinable Rotate, Trim (lossless or accurate), Flip, Crop, and Mute
operations across a dedicated ThreadPoolExecutor with real-time ffmpeg progress,
clean job cancellation, atomic Vault replacement, and zero temp file leaks.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import math
import os
import logging
import shutil
import subprocess
import tempfile
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .auth import utc_now_iso
from .config import Settings, auto_worker_defaults, make_private_tempdir
from .color_blur import (
    MAX_TIMED_BLUR_REGIONS,
    build_ffmpeg_color_filters,
    build_ffmpeg_timed_blur_chain,
    is_neutral_color,
)
from .media_timeline_cache import invalidate_media_timeline_cache
from .smart_ocr import purge_media_ocr
from .face_engine import purge_media_faces
from .crypto import decrypt_range, encrypt_file, read_header
from .db import db_conn
from .quotas import serialized_quota_write
from .proxy import notify_proxy_workers, proxy_asset_id
from .staging import choose_staging_base, encrypted_plain_bytes, get_media_stager, prepare_staging_workdir, release_staging_workdir
from .ingest import (
    asset_path,
    av1_input_decoder_args,
    generate_preview,
    generate_thumb,
    probe_video,
    sanitize_ingest_error,
)

logger = logging.getLogger("vaultplay.editor")

# L1: at most 2 concurrent frame / contact-sheet / poster extractions process-wide,
# so repeated clicks cannot pile up full-video plaintext decodes.
FRAME_EXTRACT_SLOTS = threading.BoundedSemaphore(auto_worker_defaults()["frame_extract_slots"])



def _client_safe_edit_error(exc: BaseException) -> str:
    """Return a client-facing edit error that never includes filesystem paths or ffmpeg stderr."""
    text = str(exc or "").strip()
    safe_prefixes = (
        "원본 영상을 찾을 수 없습니다.",
        "사용자가 취소함",
        "편집 결과 영상 길이가 0초입니다.",
    )
    if text in safe_prefixes:
        return text
    if "시간 초과" in text and "/" not in text and "\\" not in text and "/dev/shm" not in text:
        return "편집 시간 초과"
    lowered = text.lower()
    if "/dev/shm" in text or "/tmp" in text or "ffmpeg" in lowered or "/" in text or "\\" in text:
        return "편집에 실패했습니다."
    if len(text) > 180:
        return "편집에 실패했습니다."
    return text or "편집에 실패했습니다."


class EditQueueFull(Exception):
    """Raised when a user already has max_user_edit_jobs queued or running jobs."""


def _finite(value: Any, label: str) -> float:
    """Convert to float and reject NaN / +-Infinity with ValueError."""
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} 값이 올바른 숫자가 아닙니다.") from exc
    if not math.isfinite(num):
        raise ValueError(f"{label} 값은 유한한 숫자여야 합니다.")
    return num


@dataclass(frozen=True)
class CropRect:
    """Normalized [0..1] crop rectangle applied after rotate/flip."""

    x: float
    y: float
    w: float
    h: float

    def to_dict(self) -> dict[str, float]:
        return {
            "x": round(self.x, 4),
            "y": round(self.y, 4),
            "w": round(self.w, 4),
            "h": round(self.h, 4),
        }


@dataclass(frozen=True)
class EditParams:
    """Validated video edit operation parameters."""

    rotate: int = 0
    trim_start: float | None = None
    trim_end: float | None = None
    trim_mode: str = "accurate"
    flip_h: bool = False
    flip_v: bool = False
    crop: CropRect | None = None
    mute: bool = False
    save_mode: str = "copy"
    title: str | None = None
    # Output fidelity: original (crf 16, default) | high (crf 20) | balanced (crf 24).
    quality: str = "original"
    segments: tuple[tuple[float, float], ...] = ()
    color: dict[str, Any] | None = None
    timed_blurs: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "rotate": self.rotate,
            "trim_start": self.trim_start,
            "trim_end": self.trim_end,
            "trim_mode": self.trim_mode,
            "flip_h": self.flip_h,
            "flip_v": self.flip_v,
            "crop": self.crop.to_dict() if self.crop else None,
            "mute": self.mute,
            "save_mode": self.save_mode,
            "title": self.title,
            "quality": self.quality,
            "segments": [{"start": s, "end": e} for s, e in self.segments],
            "color": self.color,
            "timed_blurs": list(self.timed_blurs),
        }


def validate_edit_params(raw: dict[str, Any], duration_sec: float) -> EditParams:
    """Validate and normalize edit request parameters against source duration."""
    rotate = int(raw.get("rotate") or 0)
    if rotate not in (0, 90, 180, 270):
        raise ValueError("회전 각도는 0, 90, 180, 270 중 하나여야 합니다.")

    flip_h = bool(raw.get("flip_h", False))
    flip_v = bool(raw.get("flip_v", False))
    mute = bool(raw.get("mute", False))

    save_mode = str(raw.get("save_mode") or "copy").strip().lower()
    if save_mode not in ("copy", "replace"):
        raise ValueError("저장 모드는 copy 또는 replace만 지원합니다.")

    trim_mode = str(raw.get("trim_mode") or "accurate").strip().lower()
    if trim_mode not in ("accurate", "lossless"):
        raise ValueError("트림 모드는 accurate 또는 lossless만 지원합니다.")

    raw_start = raw.get("trim_start")
    raw_end = raw.get("trim_end")
    trim_start: float | None = None
    trim_end: float | None = None
    if raw_start is not None or raw_end is not None:
        s = _finite(raw_start, "시작 시간") if raw_start is not None else 0.0
        e = _finite(raw_end, "끝 시간") if raw_end is not None else duration_sec
        if s < 0:
            raise ValueError("시작 시간은 0 이상이어야 합니다.")
        if duration_sec > 0 and e > duration_sec + 0.15:
            raise ValueError("끝 시간은 영상 길이를 넘을 수 없습니다.")
        if duration_sec > 0:
            e = min(e, duration_sec)
        if e - s < 0.1:
            raise ValueError("트림 구간은 최소 0.1초 이상이어야 합니다.")
        # Ignore full-length no-op trim.
        if not (s <= 0.01 and duration_sec > 0 and abs(e - duration_sec) <= 0.05):
            trim_start = round(s, 3)
            trim_end = round(e, 3)

    crop: CropRect | None = None
    raw_crop = raw.get("crop")
    if raw_crop is not None:
        if not isinstance(raw_crop, dict):
            raise ValueError("크롭 좌표 형식이 올바르지 않습니다.")
        cx = _finite(raw_crop.get("x", 0.0), "크롭 x")
        cy = _finite(raw_crop.get("y", 0.0), "크롭 y")
        cw = _finite(raw_crop.get("w", 1.0), "크롭 w")
        ch = _finite(raw_crop.get("h", 1.0), "크롭 h")
        if cx < 0.0 or cx >= 1.0 or cy < 0.0 or cy >= 1.0:
            raise ValueError("크롭 시작 좌표는 0 이상 1 미만이어야 합니다.")
        if cw < 0.05 or cw > 1.0 or ch < 0.05 or ch > 1.0:
            raise ValueError("크롭 크기는 0.05..1.0 범위여야 합니다.")
        if cx + cw > 1.0001 or cy + ch > 1.0001:
            raise ValueError("크롭 영역이 영상 범위를 벗어납니다.")
        # Ignore full-frame no-op crop.
        if not (cx <= 0.001 and cy <= 0.001 and cw >= 0.999 and ch >= 0.999):
            crop = CropRect(
                x=max(0.0, min(cx, 1.0)),
                y=max(0.0, min(cy, 1.0)),
                w=min(cw, 1.0 - cx),
                h=min(ch, 1.0 - cy),
            )

    quality = str(raw.get("quality") or "original").strip().lower()
    if quality not in QUALITY_CRF:
        raise ValueError("화질은 original, high, balanced 중 하나여야 합니다.")

    title_raw = raw.get("title")
    title = str(title_raw).strip()[:240] if title_raw is not None and str(title_raw).strip() else None

    segments_list: list[tuple[float, float]] = []
    raw_segments = raw.get("segments")
    if raw_segments is not None:
        if not isinstance(raw_segments, list):
            raise ValueError("구간 목록 형식이 올바르지 않습니다.")
        if len(raw_segments) > 50:
            raise ValueError("구간은 최대 50개까지 지원합니다.")
        for seg in raw_segments:
            if not isinstance(seg, dict):
                raise ValueError("구간 형식이 올바르지 않습니다.")
            ss = _finite(seg.get("start"), "구간 시작")
            ee = _finite(seg.get("end"), "구간 끝")
            if ss < 0.0:
                raise ValueError("구간 시작 시간은 0 이상이어야 합니다.")
            if duration_sec > 0 and ee > duration_sec + 0.15:
                raise ValueError("구간 끝 시간은 영상 길이를 넘을 수 없습니다.")
            if duration_sec > 0:
                ee = min(ee, duration_sec)
            if ee - ss < 0.1:
                raise ValueError("각 구간은 최소 0.1초 이상이어야 합니다.")
            segments_list.append((round(ss, 3), round(ee, 3)))
        segments_list.sort(key=lambda x: (x[0], x[1]))

    raw_color = raw.get("color")
    color_dict: dict[str, Any] | None = None
    if isinstance(raw_color, dict) and not is_neutral_color(raw_color):
        color_dict = dict(raw_color)

    raw_blurs = raw.get("timed_blurs")
    blurs_tuple: tuple[dict[str, Any], ...] = ()
    if isinstance(raw_blurs, list) and raw_blurs:
        blurs_tuple = tuple(dict(b) for b in raw_blurs[:MAX_TIMED_BLUR_REGIONS] if isinstance(b, dict))

    if crop is not None or flip_h or flip_v or color_dict is not None or blurs_tuple:
        trim_mode = "accurate"

    has_op = (
        rotate != 0
        or trim_start is not None
        or bool(segments_list)
        or flip_h
        or flip_v
        or crop is not None
        or mute
        or color_dict is not None
        or bool(blurs_tuple)
    )
    if not has_op:
        raise ValueError("최소 한 가지 편집 작업(회전, 자르기, 크롭, 반전, 음소거, 색보정, 블러)을 선택해 주세요.")

    return EditParams(
        rotate=rotate,
        trim_start=trim_start,
        trim_end=trim_end,
        trim_mode=trim_mode,
        flip_h=flip_h,
        flip_v=flip_v,
        crop=crop,
        mute=mute,
        save_mode=save_mode,
        title=title,
        quality=quality,
        segments=tuple(segments_list),
        color=color_dict,
        timed_blurs=blurs_tuple,
    )


# x264 CRF (and NVENC CQ) per editor quality choice.
QUALITY_CRF = {"original": 16, "high": 20, "balanced": 24}


def _decrypt_to_file(
    enc_path: Path,
    dst_path: Path,
    master_key: bytes,
    owner_id: int,
    asset_id: str,
) -> None:
    """Stream-decrypt an LFMEv2 asset into a private temporary file."""
    hdr = read_header(enc_path)
    with open(dst_path, "wb") as out_fh:
        if hdr.plain_size > 0:
            for chunk in decrypt_range(
                enc_path, 0, hdr.plain_size - 1, master_key, owner_id, asset_id
            ):
                out_fh.write(chunk)


def _normalize_ccw_deg(deg: int) -> int:
    val = deg % 360
    if val == 270:
        return -90
    return val


_NVENC_PROBE_LOCK = threading.Lock()
_NVENC_AVAILABLE: bool | None = None


NVENC_PROBE_WIDTH = 256
NVENC_PROBE_HEIGHT = 256


def _nvenc_probe_cmd() -> list[str]:
    """Return ffmpeg probe command using >=256x256 frame (NVIDIA NVENC rejects <145px)."""
    return [
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", f"color=c=black:s={NVENC_PROBE_WIDTH}x{NVENC_PROBE_HEIGHT}:d=0.1",
        "-c:v", "h264_nvenc", "-preset", "p4", "-f", "null", "-",
    ]


def detect_nvenc_available() -> bool:
    """Probe once whether h264_nvenc actually works on this host GPU."""
    global _NVENC_AVAILABLE
    with _NVENC_PROBE_LOCK:
        if _NVENC_AVAILABLE is not None:
            return _NVENC_AVAILABLE
        try:
            proc = subprocess.run(
                _nvenc_probe_cmd(),
                capture_output=True,
                text=True,
                timeout=10,
            )
            _NVENC_AVAILABLE = proc.returncode == 0
        except Exception:
            _NVENC_AVAILABLE = False
        return _NVENC_AVAILABLE


def resolve_video_encoder(preference: str) -> str:
    pref = (preference or "auto").strip().lower()
    if pref == "libx264":
        return "libx264"
    if pref == "nvenc":
        return "h264_nvenc" if detect_nvenc_available() else "libx264"
    return "h264_nvenc" if detect_nvenc_available() else "libx264"


def _build_ffmpeg_command(
    src_file: Path,
    out_file: Path,
    params: EditParams,
    existing_rotation_ccw: int,
    ffmpeg_threads: int,
    encoder: str = "libx264",
    src_codec: str = "",
) -> tuple[list[str], bool]:
    """Construct the optimal 4K-safe ffmpeg command (returns (cmd, used_nvenc))."""
    has_trim = params.trim_start is not None and params.trim_end is not None
    # Non-original quality always re-encodes so the chosen CRF is actually applied.
    has_color = params.color is not None and not is_neutral_color(params.color)
    has_blurs = bool(params.timed_blurs)
    needs_reencode = (
        params.flip_h
        or params.flip_v
        or params.crop is not None
        or has_color
        or has_blurs
        or (has_trim and params.trim_mode != "lossless")
        or params.quality != "original"
        or (params.rotate != 0 and params.quality != "original")
    )

    cmd = ["ffmpeg", "-y", "-v", "error", "-progress", "pipe:1", "-nostats"]

    if not needs_reencode:
        # Fast lossless path: input-side -ss aligns cleanly on IDR keyframes (zero frozen frames).
        if params.rotate != 0:
            new_ccw = _normalize_ccw_deg(existing_rotation_ccw - params.rotate)
            cmd.extend(["-display_rotation", str(new_ccw)])
        if has_trim:
            cmd.extend(["-ss", f"{params.trim_start:.3f}", "-to", f"{params.trim_end:.3f}"])
        cmd.extend(["-i", str(src_file), "-map", "0:v:0"])
        if params.mute:
            cmd.append("-an")
        else:
            cmd.extend(["-map", "0:a?"])
            cmd.extend(["-c:a", "copy"])
        cmd.extend([
            "-c:v", "copy",
            "-avoid_negative_ts", "make_zero",
            "-movflags", "+faststart",
            str(out_file),
        ])
        return cmd, False

    # Accurate re-encode path: frame-accurate trim, flip, and/or crop.
    if has_trim:
        cmd.extend(["-ss", f"{params.trim_start:.3f}", "-to", f"{params.trim_end:.3f}"])
    cmd.extend(av1_input_decoder_args(src_codec))
    cmd.extend(["-i", str(src_file)])

    vfilters: list[str] = []
    if params.rotate == 90:
        vfilters.append("transpose=1")
    elif params.rotate == 180:
        vfilters.append("hflip,vflip")
    elif params.rotate == 270:
        vfilters.append("transpose=2")

    if params.flip_h:
        vfilters.append("hflip")
    if params.flip_v:
        vfilters.append("vflip")

    if params.crop is not None:
        c = params.crop
        # Guarantee even dimensions >= 16px for h264 / yuv420p.
        w_expr = rf"max(16\,trunc(iw*{c.w:.6f}/2)*2)"
        h_expr = rf"max(16\,trunc(ih*{c.h:.6f}/2)*2)"
        x_expr = f"trunc(iw*{c.x:.6f}/2)*2"
        y_expr = f"trunc(ih*{c.y:.6f}/2)*2"
        vfilters.append(f"crop={w_expr}:{h_expr}:{x_expr}:{y_expr}")
    else:
        # Ensure even dimensions even on odd-sized source clips.
        vfilters.append("scale=trunc(iw/2)*2:trunc(ih/2)*2")

    color_filters = build_ffmpeg_color_filters(params.color)
    if color_filters:
        vfilters.extend(color_filters)
    if has_trim:
        # v1.4.0: reset video PTS to 0.000s so accurate trims never start with a frozen/delayed frame.
        vfilters.append("setpts=PTS-STARTPTS")

    if params.timed_blurs:
        p_probe = probe_video(src_file)
        cw = p_probe.width if params.rotate not in (90, 270) else p_probe.height
        ch = p_probe.height if params.rotate not in (90, 270) else p_probe.width
        if params.crop is not None:
            cw = max(16, int(cw * params.crop.w) - (int(cw * params.crop.w) % 2))
            ch = max(16, int(ch * params.crop.h) - (int(ch * params.crop.h) % 2))
        cw = max(16, cw - (cw % 2))
        ch = max(16, ch - (ch % 2))
        fc_lines: list[str] = []
        base_chain = ",".join(vfilters) if vfilters else "scale=trunc(iw/2)*2:trunc(ih/2)*2"
        fc_lines.append(f"[0:v]{base_chain},format=yuv420p[v_pre]")
        tb_lines, tb_lbl = build_ffmpeg_timed_blur_chain("[v_pre]", "ed", list(params.timed_blurs), cw, ch)
        fc_lines.extend(tb_lines)
        cmd.extend(["-filter_complex", ";".join(fc_lines), "-map", tb_lbl])
        if not params.mute:
            cmd.extend(["-map", "0:a?"])
    elif vfilters:
        cmd.extend(["-vf", ",".join(vfilters)])

    use_nvenc = encoder == "h264_nvenc"
    if use_nvenc:
        cmd.extend([
            "-c:v", "h264_nvenc",
            "-preset", "p4",
            "-cq", str(QUALITY_CRF.get(params.quality, 16)),
            "-pix_fmt", "yuv420p",
        ])
    else:
        cmd.extend([
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", str(QUALITY_CRF.get(params.quality, 16)),
            "-pix_fmt", "yuv420p",
            "-threads", str(max(1, ffmpeg_threads)),
        ])
    if has_trim:
        # Zero B-frame reorder delay keeps first-frame PTS <= 0.05s and makes trimmed playback seek-instant.
        cmd.extend(["-bf", "0"])
    cmd.extend(["-avoid_negative_ts", "make_zero", "-movflags", "+faststart"])
    if params.mute:
        cmd.append("-an")
    elif has_trim:
        # v1.4.0: re-encode audio cleanly on accurate trim so negative-PTS copied audio packets
        # cannot shift video start forward by 0.3-0.9s (fixes <1s initial freeze).
        cmd.extend(["-c:a", "aac", "-b:a", "192k", "-af", "asetpts=PTS-STARTPTS"])
    else:
        cmd.extend(["-c:a", "copy"])
    cmd.append(str(out_file))
    return cmd, use_nvenc


def extract_and_replace_poster(
    *,
    settings: Settings,
    master_key: bytes,
    owner_id: int,
    media_id: str,
    at_sec: float,
    thumb_cache: Any = None,
) -> dict[str, Any]:
    """Extract a poster frame at at_sec, encrypt, verify, and atomically swap thumb_asset_id."""
    with db_conn(settings.db_path) as con:
        row = con.execute(
            "SELECT id, video_asset_id, thumb_asset_id, duration_sec, source_name, codec "
            "FROM media_items WHERE id = ? AND owner_id = ? AND deleted_at IS NULL",
            (media_id, owner_id),
        ).fetchone()
    if row is None:
        raise LookupError("미디어를 찾을 수 없습니다.")

    video_aid = str(row["video_asset_id"])
    old_thumb_aid = str(row["thumb_asset_id"])
    duration_sec = float(row["duration_sec"] or 0.0)
    src_ext = Path(str(row["source_name"] or "video.mp4")).suffix.lower() or ".mp4"
    enc_video = asset_path(settings.vault_dir, video_aid)
    new_thumb_aid = f"thb_{uuid.uuid4().hex}"
    new_thumb_dst = asset_path(settings.vault_dir, new_thumb_aid)

    poster_need = max(encrypted_plain_bytes(enc_video) + 8 * 1024 * 1024, 8 * 1024 * 1024)
    tmpdir_path, _poster_token = prepare_staging_workdir(settings.tmp_dir, poster_need, "vp-poster-")
    tmpdir = str(tmpdir_path)
    try:
        tmp_root = Path(tmpdir)
        thumb_jpg = tmp_root / "poster.jpg"
        with get_media_stager().stage_asset(
            enc_path=enc_video,
            master_key=master_key,
            owner_id=owner_id,
            asset_id=video_aid,
            tmp_fallback=settings.tmp_dir,
            suffix=src_ext,
        ) as plain_src:
            generate_thumb(
                plain_src,
                thumb_jpg,
                duration_sec,
                at_sec=max(0.0, _finite(at_sec, "대표 프레임 시간")),
                threads=settings.ffmpeg_threads,
                codec=str(row["codec"] or ""),
            )
        encrypt_file(thumb_jpg, new_thumb_dst, master_key, owner_id, new_thumb_aid)
    except Exception:
        new_thumb_dst.unlink(missing_ok=True)
        raise
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
        release_staging_workdir(_poster_token)

    with db_conn(settings.db_path) as con:
        cur = con.execute(
            "UPDATE media_items SET thumb_asset_id = ? "
            "WHERE id = ? AND owner_id = ? AND deleted_at IS NULL",
            (new_thumb_aid, media_id, owner_id),
        )
        if cur.rowcount == 0:
            new_thumb_dst.unlink(missing_ok=True)
            raise LookupError("미디어를 찾을 수 없습니다.")

    if thumb_cache is not None and old_thumb_aid and old_thumb_aid != new_thumb_aid:
        thumb_cache.evict_asset(owner_id, old_thumb_aid)
    try:
        asset_path(settings.vault_dir, old_thumb_aid).unlink(missing_ok=True)
    except OSError:
        pass

    return {
        "ok": True,
        "media_id": media_id,
        "thumb_url": f"/api/media/{media_id}/thumb",
    }


def _fmt_sec_short(sec: float) -> str:
    s = max(0, int(round(sec)))
    m, r = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{r:02d}" if h else f"{m}:{r:02d}"


def _build_edit_summary(params: dict[str, Any], save_mode: str) -> str:
    parts: list[str] = []
    ts = params.get("trim_start")
    te = params.get("trim_end")
    if ts is not None and te is not None:
        parts.append(f"구간 {_fmt_sec_short(float(ts))}–{_fmt_sec_short(float(te))}")
    rot = int(params.get("rotate") or 0) % 360
    if rot:
        parts.append(f"{rot}° 회전")
    if params.get("flip_h"):
        parts.append("좌우 반전")
    if params.get("flip_v"):
        parts.append("상하 반전")
    if params.get("crop"):
        parts.append("크롭")
    if params.get("mute"):
        parts.append("음소거")
    q = str(params.get("quality") or "original")
    if q == "high":
        parts.append("고화질")
    elif q == "balanced":
        parts.append("균형 화질")
    else:
        parts.append("원본 화질")
    parts.append("덮어쓰기" if save_mode == "replace" else "사본 저장")
    return " · ".join(parts)


def _compute_duration_ms(created_at: str, updated_at: str, status: str) -> int | None:
    if status not in ("done", "failed", "canceled"):
        return None
    try:
        t0 = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        t1 = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
        return max(0, int((t1 - t0).total_seconds() * 1000))
    except Exception:
        return None


def serialize_edit_job(row: Any) -> dict[str, Any]:
    """Serialize an edit_jobs DB row into a safe API dictionary."""
    try:
        params = json.loads(str(row["params_json"] or "{}"))
    except json.JSONDecodeError:
        params = {}
    save_mode = str(row["save_mode"])
    status = str(row["status"])
    created_at = str(row["created_at"])
    updated_at = str(row["updated_at"])
    return {
        "id": str(row["id"]),
        "source_media_id": row["source_media_id"],
        "result_media_id": row["result_media_id"],
        "save_mode": save_mode,
        "params": params,
        "summary": _build_edit_summary(params, save_mode),
        "status": status,
        "progress": int(row["progress"] or 0),
        "error": sanitize_ingest_error(str(row["error"] or "")),
        "source_title": str(row["source_title"]) if "source_title" in row.keys() and row["source_title"] else "",
        "result_title": str(row["result_title"]) if "result_title" in row.keys() and row["result_title"] else "",
        "created_at": created_at,
        "updated_at": updated_at,
        "duration_ms": _compute_duration_ms(created_at, updated_at, status),
    }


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
            out_ext = ".mp4" if src_ext in (".mp4", ".m4v", ".mov") else src_ext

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

                if params.trim_mode == "lossless" and not has_visual_fx:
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
                            "ffmpeg", "-y", "-v", "error",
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
                            raise RuntimeError(f"무손실 구간 분할 실패: {(proc_s.stderr or '').strip()[:200]}")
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
                            "ffmpeg", "-y", "-v", "error",
                            "-f", "concat", "-safe", "0",
                            "-i", str(list_file),
                            "-c", "copy",
                            "-movflags", "+faststart",
                            str(plain_out),
                        ]
                        proc_c = subprocess.run(cat_cmd, cwd=str(seg_dir), capture_output=True, text=True, timeout=180, check=False)
                        if proc_c.returncode != 0 or not plain_out.is_file() or plain_out.stat().st_size == 0:
                            raise RuntimeError(f"무손실 구간 병합 실패: {(proc_c.stderr or '').strip()[:200]}")
                    multi_seg_done = True
                else:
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
                            "ffmpeg", "-y", "-v", "error",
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
                )
                rc, stderr_text = _run_ffmpeg_once(fb_cmd)

            if self._is_canceled(job_id):
                self._update_job(job_id, owner_id, status="canceled", error="사용자가 취소함")
                return

            if rc != 0 or not plain_out.exists() or plain_out.stat().st_size == 0:
                err = stderr_text.strip()[:300]
                raise RuntimeError(f"ffmpeg 편집 실패: {err or 'unknown error'}")

            self._update_job(job_id, owner_id, progress=90)
            out_probe = probe_video(plain_out)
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
            mime_type = "video/mp4" if out_ext == ".mp4" else str(src["mime_type"])
            old_assets_to_unlink: list[Path] = []

            if params.save_mode == "copy":
                new_media_id = uuid.uuid4().hex
                new_title = params.title or f"{src['title']} (편집)"
                new_source_name = f"{Path(str(src['source_name'] or 'video')).stem}_edited{out_ext}"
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
                old_assets_to_unlink = [
                    asset_path(vault_dir, str(src["video_asset_id"])),
                    asset_path(vault_dir, str(src["thumb_asset_id"])),
                    asset_path(vault_dir, str(src["preview_asset_id"])),
                ]
                # The streaming proxy was made from the old original; drop it and
                # let the background proxy worker rebuild from the new content.
                old_proxy_aid = proxy_asset_id(src["proxy_relpath"] if "proxy_relpath" in src.keys() else None)
                if old_proxy_aid:
                    old_assets_to_unlink.append(asset_path(vault_dir, old_proxy_aid))
                # v0.2.3 cached HD / upgraded-sm previews are keyed by the old preview id.
                from .preview_hd import preview_cache_paths
                old_assets_to_unlink.extend(
                    preview_cache_paths(vault_dir, str(src["preview_asset_id"]))
                )
                with db_conn(self.settings.db_path) as con:
                    cur = con.execute(
                        "UPDATE media_items SET "
                        "duration_sec = ?, width = ?, height = ?, fps = ?, codec = ?, "
                        "mime_type = ?, plain_size = ?, video_asset_id = ?, "
                        "thumb_asset_id = ?, preview_asset_id = ?, edited_at = ?, "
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

            for old_p in old_assets_to_unlink:
                try:
                    old_p.unlink(missing_ok=True)
                except OSError:
                    pass

            self._update_job(
                job_id,
                owner_id,
                status="done",
                progress=100,
                result_media_id=result_media_id,
                error="",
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
                self._update_job(job_id, owner_id, status="canceled", error="사용자가 취소함")
            else:
                logger.warning("Edit job %s failed: %s", job_id, exc)
                self._update_job(job_id, owner_id, status="failed", error=_client_safe_edit_error(exc))
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
            release_staging_workdir(_edit_token)
            with self._lock:
                self._futures.pop(job_id, None)
                self._canceled.discard(job_id)

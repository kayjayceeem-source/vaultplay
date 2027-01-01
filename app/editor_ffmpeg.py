"""FFmpeg command builders, validation, poster extraction, and job serialization for KeepPlay Quick Edit."""


from __future__ import annotations
from .thumb_urls import media_thumb_url
from .ffmpeg_bin import ffmpeg_bin, ffprobe_bin, nvenc_gpu_args

import json
import math
import logging
import shutil
import subprocess
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import Settings, auto_worker_defaults
from .color_blur import (
    MAX_TIMED_BLUR_REGIONS,
    build_ffmpeg_color_filters,
    build_ffmpeg_timed_blur_chain,
    is_neutral_color,
)
from .crypto import decrypt_range, encrypt_file, read_header
from .db import db_conn
from .staging import encrypted_plain_bytes, get_media_stager, prepare_staging_workdir, release_staging_workdir
from .ingest import (
    asset_path,
    av1_input_decoder_args,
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
    flip_h, flip_v, mute, rotate, save_mode, trim_mode = _validate_edit_params_sub2(raw)
    crop, quality, segments_list, title, trim_end, trim_start = _validate_edit_params_sub(duration_sec, raw, trim_mode)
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
QUALITY_CRF = {"original": 20, "high": 20, "balanced": 24}
QUALITY_NVENC_CQ = {"original": 21, "high": 21, "balanced": 25}


def _fallback_video_maxrate_bps(width: int, height: int) -> int:
    short_side = min(max(1, int(width)), max(1, int(height)))
    if short_side >= 2160:
        return 18_000_000
    if short_side >= 1080:
        return 6_000_000
    if short_side >= 720:
        return 3_500_000
    return 2_000_000


def _absolute_video_maxrate_bps(width: int, height: int) -> int:
    """Resolution-scaled ceiling: 1080p 15 Mbps, 4K 35 Mbps (review I2)."""
    short_side = min(max(1, int(width)), max(1, int(height)))
    if short_side >= 2160:
        return 35_000_000
    if short_side >= 1440:
        return 24_000_000
    if short_side >= 1080:
        return 15_000_000
    if short_side >= 720:
        return 8_000_000
    return 4_000_000


def probe_stream_bitrates(src_file: Path) -> dict[str, int]:
    """Return video_bps, audio_bps, width, height via ffprobe (0 when unknown)."""
    out = {"video_bps": 0, "audio_bps": 0, "width": 0, "height": 0}
    try:
        proc = subprocess.run(
            [
                ffprobe_bin(), "-v", "error", "-print_format", "json",
                "-show_format", "-show_streams", str(src_file),
            ],
            capture_output=True, text=True, timeout=15, check=False,
        )
        if proc.returncode != 0 or not proc.stdout:
            return out
        data = json.loads(proc.stdout)
        fmt_bps = int(float((data.get("format") or {}).get("bit_rate") or 0))
        for st in (data.get("streams") or []):
            ctype = st.get("codec_type")
            sbps = int(float(st.get("bit_rate") or 0))
            if ctype == "video" and out["width"] == 0:
                out["width"] = int(st.get("width") or 0)
                out["height"] = int(st.get("height") or 0)
                if sbps > 0:
                    out["video_bps"] = sbps
            elif ctype == "audio" and out["audio_bps"] == 0:
                if sbps > 0:
                    out["audio_bps"] = sbps
        if out["video_bps"] <= 0 and fmt_bps > 0:
            est = fmt_bps - out["audio_bps"]
            if est > 100_000:
                out["video_bps"] = est
    except Exception:
        pass
    return out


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
        ffmpeg_bin(), "-y", "-v", "error",
        "-f", "lavfi", "-i", f"color=c=black:s={NVENC_PROBE_WIDTH}x{NVENC_PROBE_HEIGHT}:d=0.1",
        "-c:v", "h264_nvenc", *nvenc_gpu_args(), "-preset", "p4", "-f", "null", "-",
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



def edit_needs_reencode(params: EditParams, *, force_reencode: bool = False) -> bool:
    """True when the edit must re-encode video (so the output must be a safe .mp4).

    force_reencode is set when a lossless stream-copy attempt failed and the job
    retries through the safe re-encode path.
    """
    if force_reencode:
        return True
    has_trim = params.trim_start is not None and params.trim_end is not None
    # Non-original quality always re-encodes so the chosen CRF is actually applied.
    has_color = params.color is not None and not is_neutral_color(params.color)
    has_blurs = bool(params.timed_blurs)
    return bool(
        params.flip_h
        or params.flip_v
        or params.crop is not None
        or has_color
        or has_blurs
        or (has_trim and params.trim_mode != "lossless")
        or params.quality != "original"
        or (params.rotate != 0 and params.quality != "original")
    )




def output_ext_for_edit(src_ext: str, params: EditParams, *, force_reencode: bool = False) -> str:
    """v1.6.0: Output container is fixed to H.264 .mp4 (never re-encode to VP9/AV1 or emit .webm)."""
    return ".mp4"


def _build_ffmpeg_command(
    src_file: Path,
    out_file: Path,
    params: EditParams,
    existing_rotation_ccw: int,
    ffmpeg_threads: int,
    encoder: str = "libx264",
    src_codec: str = "",
    force_reencode: bool = False,
) -> tuple[list[str], bool]:
    """Construct the optimal 4K-safe ffmpeg command (returns (cmd, used_nvenc))."""
    has_trim = params.trim_start is not None and params.trim_end is not None
    needs_reencode = edit_needs_reencode(params, force_reencode=force_reencode)
    # v1.6.0: Output codec is fixed to H.264 MP4. Non-H.264 sources (e.g. VP9/AV1/WebM)
    # cannot be stream-copied as H.264 MP4 and auto-fall back to bitrate-capped H.264 re-encode.
    if not needs_reencode and src_codec and src_codec.lower() not in ("h264", "avc", "avc1"):
        needs_reencode = True

    cmd = [ffmpeg_bin(), "-y", "-v", "error", "-progress", "pipe:1", "-nostats"]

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
    __build_ffmpeg_command_sub(cmd, has_trim, params, src_file)

    # v1.6.0: Cap output bitrate to source_video_bps * pixel_ratio * 1.1 so re-encoding
    # already-compressed Shorts/Web videos never balloons file size (e.g. 10MB -> 75MB).
    br_info = probe_stream_bitrates(src_file)
    use_nvenc = __build_ffmpeg_command_sub2(br_info, cmd, encoder, ffmpeg_threads, params)
    if has_trim:
        # Keep B-frames enabled for compression efficiency; force frame 0 as IDR keyframe
        # alongside setpts=PTS-STARTPTS + asetpts=PTS-STARTPTS + avoid_negative_ts make_zero.
        cmd.extend(["-force_key_frames", "expr:eq(n,0)"])
    cmd.extend(["-avoid_negative_ts", "make_zero", "-movflags", "+faststart"])
    if params.mute:
        cmd.append("-an")
    else:
        # Do not upscale <=128k source audio to 192k; match source bitrate when <=128k.
        src_abps = br_info["audio_bps"]
        if 0 < src_abps <= 128_000:
            ak = max(64, min(128, int(round(src_abps / 1000.0))))
            a_bitrate = f"{ak}k"
        else:
            a_bitrate = "192k"
        cmd.extend(["-c:a", "aac", "-b:a", a_bitrate])
        if has_trim:
            # v1.4.0: reset audio PTS on accurate trim so negative-PTS packets
            # cannot shift video start forward by 0.3-0.9s (fixes <1s initial freeze).
            cmd.extend(["-af", "asetpts=PTS-STARTPTS"])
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
    # v1.6.2 N1: legacy compressed copies may share this thumbnail; delete only if unused.
    if old_thumb_aid and old_thumb_aid != new_thumb_aid:
        from .asset_refs import unlink_unreferenced_assets
        with db_conn(settings.db_path) as con:
            unlink_unreferenced_assets(con, settings.vault_dir, [old_thumb_aid])

    return {
        "ok": True,
        "media_id": media_id,
        "thumb_url": media_thumb_url(owner_id, media_id, new_thumb_aid),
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
        "duration_ms": (
            int(row["duration_ms"])
            if "duration_ms" in row.keys() and row["duration_ms"] is not None
            else _compute_duration_ms(created_at, updated_at, status)
        ),
    }




def _probe_stream_rotation(stream: dict) -> int:
    """Display rotation in degrees from ffprobe side data or the legacy rotate tag."""
    for sd in stream.get("side_data_list") or []:
        if isinstance(sd, dict) and "rotation" in sd:
            try:
                return int(round(float(sd["rotation"])))
            except (TypeError, ValueError):
                pass
    try:
        return int(round(float((stream.get("tags") or {}).get("rotate", 0))))
    except (TypeError, ValueError):
        return 0


def detect_black_bars_crop(
    src_file: Path,
    *,
    width: int = 0,
    height: int = 0,
    duration_sec: float = 0.0,
) -> dict[str, float] | None:
    """Detect letterbox/pillarbox black bars using ffmpeg cropdetect and return normalized {x,y,w,h}."""
    import re as _re
    if width <= 0 or height <= 0:
        try:
            import json as _json

            probe = subprocess.run(
                [
                    ffprobe_bin(), "-v", "error", "-select_streams", "v:0",
                    "-show_entries", "stream=width,height:stream_side_data=rotation:stream_tags=rotate",
                    "-of", "json", str(src_file),
                ],
                capture_output=True, text=True, timeout=15, check=False,
            )
            streams = (_json.loads(probe.stdout or "{}").get("streams") or [{}])
            st = streams[0] if streams else {}
            width, height = int(st.get("width") or 0), int(st.get("height") or 0)
            # I2: cropdetect reports the autorotated (displayed) frame, so compare against display size.
            if abs(_probe_stream_rotation(st)) % 180 == 90:
                width, height = height, width
        except Exception:
            return None
    if width <= 0 or height <= 0:
        return None
    seek = max(0.0, min(duration_sec * 0.25, 2.0)) if duration_sec > 0.5 else 0.0
    cmd = [
        ffmpeg_bin(), "-hide_banner", "-ss", f"{seek:.2f}", "-i", str(src_file),
        "-t", "2.0", "-vf", "cropdetect=24:2:0", "-f", "null", "-",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=20, check=False)
    matches = _re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)", res.stderr or "")
    if not matches:
        return None
    cw, ch, cx, cy = (int(v) for v in matches[-1])
    if cw <= 0 or ch <= 0 or cw > width or ch > height:
        return None
    if (width - cw) < max(4, int(width * 0.02)) and (height - ch) < max(4, int(height * 0.02)):
        return None
    nx = round(max(0.0, cx / width), 6)
    ny = round(max(0.0, cy / height), 6)
    return {
        "x": nx,
        "y": ny,
        "w": round(min(1.0 - nx, cw / width), 6),
        "h": round(min(1.0 - ny, ch / height), 6),
    }


# Public aliases for cross-module use
build_edit_summary = _build_edit_summary
build_ffmpeg_command = _build_ffmpeg_command
client_safe_edit_error = _client_safe_edit_error
compute_duration_ms = _compute_duration_ms
decrypt_to_file = _decrypt_to_file
finite = _finite
fmt_sec_short = _fmt_sec_short
normalize_ccw_deg = _normalize_ccw_deg
nvenc_probe_cmd = _nvenc_probe_cmd


# Public aliases for cross-module use
absolute_video_maxrate_bps = _absolute_video_maxrate_bps
fallback_video_maxrate_bps = _fallback_video_maxrate_bps


def _validate_edit_params_sub(duration_sec, raw, trim_mode):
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
    return crop, quality, segments_list, title, trim_end, trim_start



def __build_ffmpeg_command_sub(cmd, has_trim, params, src_file):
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
        # Round to the nearest even pixel. Truncating turns tiny normalized-coordinate
        # errors into a 2 px shift, which leaves a thin black line after removing bars.
        # L3: rounding up can exceed an odd source size (641 -> 642), which makes crop fail.
        # Cap each side at the largest even size that fits, then keep x+w / y+h inside the frame.
        w_expr = rf"min(trunc(iw/2)*2\,max(16\,round(iw*{c.w:.6f}/2)*2))"
        h_expr = rf"min(trunc(ih/2)*2\,max(16\,round(ih*{c.h:.6f}/2)*2))"
        x_expr = rf"min(round(iw*{c.x:.6f}/2)*2\,iw-({w_expr}))"
        y_expr = rf"min(round(ih*{c.y:.6f}/2)*2\,ih-({h_expr}))"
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



def _validate_edit_params_sub2(raw):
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

    raw_trim_mode = raw.get("trim_mode")
    if raw_trim_mode is None or str(raw_trim_mode).strip() == "":
        # v1.6.0: Trim-only edits default to lossless stream copy (keyframe-aligned);
        # any visual/audio/quality edit defaults to accurate H.264 MP4 re-encode.
        _has_crop = raw.get("crop") is not None
        _has_color = bool(raw.get("color")) and not is_neutral_color(raw.get("color"))
        _has_blurs = bool(raw.get("timed_blurs"))
        _q = str(raw.get("quality") or "original").strip().lower()
        _trim_only = (
            rotate == 0
            and not flip_h
            and not flip_v
            and not mute
            and not _has_crop
            and not _has_color
            and not _has_blurs
            and _q == "original"
        )
        trim_mode = "lossless" if _trim_only else "accurate"
    else:
        trim_mode = str(raw_trim_mode).strip().lower()
    return flip_h, flip_v, mute, rotate, save_mode, trim_mode



def __build_ffmpeg_command_sub2(br_info, cmd, encoder, ffmpeg_threads, params):
    pixel_ratio = 1.0
    if params.crop is not None:
        pixel_ratio = max(0.1, min(1.0, float(params.crop.w) * float(params.crop.h)))
    base_vbps = br_info["video_bps"]
    if base_vbps <= 0:
        base_vbps = _fallback_video_maxrate_bps(br_info["width"] or 1920, br_info["height"] or 1080)
    maxrate_bps = max(400_000, int(round(base_vbps * pixel_ratio * 1.10)))
    # I2: a corrupt or crafted bit_rate must not lift the cap without bound.
    maxrate_bps = min(maxrate_bps, _absolute_video_maxrate_bps(br_info["width"] or 1920, br_info["height"] or 1080))
    # F045: a 2x VBV buffer let short edited copies (a few seconds) overshoot the cap
    # by ~1.38x source_bps * pixel_ratio. A 0.5x buffer keeps the overshoot near the cap
    # (measured SSIM 0.990 vs 0.995 on a synthetic 720p clip).
    bufsize_bps = max(200_000, maxrate_bps // 2)

    use_nvenc = encoder == "h264_nvenc"
    if use_nvenc:
        cmd.extend([
            "-c:v", "h264_nvenc",
            *nvenc_gpu_args(),
            "-preset", "p4",
            "-rc", "vbr",
            "-cq", str(QUALITY_NVENC_CQ.get(params.quality, 21)),
            "-b:v", "0",
            "-maxrate", str(maxrate_bps),
            "-bufsize", str(bufsize_bps),
            "-pix_fmt", "yuv420p",
        ])
    else:
        cmd.extend([
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", str(QUALITY_CRF.get(params.quality, 20)),
            "-maxrate", str(maxrate_bps),
            "-bufsize", str(bufsize_bps),
            "-pix_fmt", "yuv420p",
            "-threads", str(max(1, ffmpeg_threads)),
        ])
    return use_nvenc


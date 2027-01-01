"""Studio render FFmpeg canvas, transform, fit, audio tempo, prerender concat, and ffprobe verification helpers."""

from __future__ import annotations
from .ffmpeg_bin import ffmpeg_bin, ffprobe_bin, nvenc_gpu_args

import json
import logging
import math
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable, Optional

from .studio_render_overlays import (
    ExportVerification,
    MediaProbe,
    StudioRenderCanceled,
    MAX_STUDIO_FPS,
    MIN_STUDIO_FPS,
    STUDIO_FPS,
    StudioRenderError,
    safe_float as _safe_float,
    probe_media,
    run_cancellable,
)

logger = logging.getLogger("vaultplay.studio_render")

def _even(n: int) -> int:
    return max(2, int(n) - (int(n) % 2))


# Studio output caps (M1): tall screenshots / huge photos must not produce
# canvases whose overlay RGBA buffers (one per overlay, up to 30) exhaust RAM.
MAX_STUDIO_DIM = 3840
MAX_STUDIO_PIXELS = 3840 * 2160


def _cap_canvas(w: int, h: int) -> tuple[int, int]:
    """Scale (w, h) down, keeping aspect ratio, so it fits the Studio caps."""
    w, h = max(2, int(w)), max(2, int(h))
    if max(w, h) <= MAX_STUDIO_DIM and w * h <= MAX_STUDIO_PIXELS:
        return (w, h)
    scale = min(MAX_STUDIO_DIM / max(w, h), math.sqrt(MAX_STUDIO_PIXELS / (w * h)))
    w = _even(math.floor(w * scale))
    h = _even(math.floor(h * scale))
    # _even() rounds down, but guard against float edge cases explicitly.
    while max(w, h) > MAX_STUDIO_DIM or w * h > MAX_STUDIO_PIXELS:
        if w >= h and w > 2:
            w -= 2
        elif h > 2:
            h -= 2
        else:
            break
    return (max(2, w), max(2, h))


def resolve_canvas(
    aspect_ratio: str,
    quality: str,
    first_w: int,
    first_h: int,
    resolution: str = "",
) -> tuple[int, int]:
    """Return even (width, height) target canvas dimensions honoring resolution preset & aspect ratio."""
    res = (resolution or "").lower()
    # Determine short-side target for explicit presets; "original" keeps source scale when valid
    if res == "720p":
        short_side = 720
    elif res == "1080p":
        short_side = 1080
    elif res == "4k":
        short_side = 2160
    elif res == "original" and first_w > 0 and first_h > 0:
        if aspect_ratio in ("auto", "source", "original"):
            return _cap_canvas(_even(first_w), _even(first_h))
        short_side = min(first_w, first_h)
    else:
        short_side = 1080 if quality == "high" else 720

    if aspect_ratio == "16:9":
        return _cap_canvas(_even(round(short_side * 16 / 9)), _even(short_side))
    if aspect_ratio == "9:16":
        return _cap_canvas(_even(short_side), _even(round(short_side * 16 / 9)))
    if aspect_ratio == "1:1":
        return _cap_canvas(_even(short_side), _even(short_side))
    if aspect_ratio == "4:3":
        return _cap_canvas(_even(round(short_side * 4 / 3)), _even(short_side))

    # "auto" / "source" / "original"
    if first_w > 0 and first_h > 0:
        if first_h > first_w:
            h = _even(round(short_side * first_h / first_w))
            return _cap_canvas(_even(short_side), h)
        w = _even(round(short_side * first_w / first_h))
        return _cap_canvas(w, _even(short_side))
    return _cap_canvas(_even(round(short_side * 16 / 9)), _even(short_side))


def _has_clip_transform(clip: dict[str, Any]) -> bool:
    rot = int(clip.get("rotate") or 0) % 360
    if rot in (90, 180, 270):
        return True
    if bool(clip.get("flip_h")) or bool(clip.get("flip_v")):
        return True
    crop = clip.get("crop")
    if isinstance(crop, dict):
        x = float(crop.get("x") or 0.0)
        y = float(crop.get("y") or 0.0)
        w = float(crop.get("w") if crop.get("w") is not None else 1.0)
        h = float(crop.get("h") if crop.get("h") is not None else 1.0)
        if x > 0.001 or y > 0.001 or w < 0.999 or h < 0.999:
            return True
    return False


def _transform_filter(src_label: str, idx: int, clip: dict[str, Any]) -> tuple[list[str], str]:
    """Apply FullQuickEdit per-clip transforms (rotate, flip_h/v, normalized crop) before fit."""
    steps: list[str] = []
    rot = int(clip.get("rotate") or 0) % 360
    if rot == 90:
        steps.append("transpose=1")
    elif rot == 180:
        steps.append("transpose=1,transpose=1")
    elif rot == 270:
        steps.append("transpose=2")
    if bool(clip.get("flip_h")):
        steps.append("hflip")
    if bool(clip.get("flip_v")):
        steps.append("vflip")
    crop = clip.get("crop")
    if isinstance(crop, dict):
        x = max(0.0, min(0.95, float(crop.get("x") or 0.0)))
        y = max(0.0, min(0.95, float(crop.get("y") or 0.0)))
        w = max(0.05, min(1.0 - x, float(crop.get("w") if crop.get("w") is not None else 1.0)))
        h = max(0.05, min(1.0 - y, float(crop.get("h") if crop.get("h") is not None else 1.0)))
        if x > 0.001 or y > 0.001 or w < 0.999 or h < 0.999:
            steps.append(
                f"crop=w='max(2,trunc(iw*{w:.6f}/2)*2)':h='max(2,trunc(ih*{h:.6f}/2)*2)'"
                f":x='trunc(iw*{x:.6f}/2)*2':y='trunc(ih*{y:.6f}/2)*2'"
            )
    if not steps:
        return [], src_label
    out_lbl = f"[xf_{idx}]"
    return [f"{src_label}{','.join(steps)}{out_lbl}"], out_lbl


def _is_keyframe_aligned(src_path: Path, in_sec: float, tol: float = 0.15) -> bool:
    """Verify via ffprobe that in_sec is within tol seconds of a video keyframe before stream-copy."""
    if in_sec <= 0.05:
        return True
    win_start = max(0.0, in_sec - 1.0)
    cmd = [
        ffprobe_bin(),
        "-v", "error",
        "-select_streams", "v:0",
        "-skip_frame", "nokey",
        "-read_intervals", f"{win_start:.3f}%+2.0",
        "-show_entries", "frame=best_effort_timestamp_time,pkt_pts_time",
        "-of", "csv=p=0",
        str(src_path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=False)
    except Exception:
        return False
    if proc.returncode != 0:
        return False
    for line in (proc.stdout or "").splitlines():
        for tok in line.strip().split(","):
            tok = tok.strip()
            if not tok:
                continue
            # Skip "N/A" / non-numeric timestamps instead of treating them as 0.0,
            # which would falsely align 0.05 < in_sec <= tol.
            try:
                val = float(tok)
            except ValueError:
                continue
            if math.isfinite(val) and abs(val - in_sec) <= tol:
                return True
    return False


def _atempo_chain(speed: float) -> str:
    parts: list[str] = []
    s = max(0.2, min(4.0, float(speed)))
    while s < 0.5:
        parts.append("atempo=0.5")
        s /= 0.5
    while s > 2.0:
        parts.append("atempo=2.0")
        s /= 2.0
    parts.append(f"atempo={s:.6f}")
    return ",".join(parts)


def _fit_filter(
    src_label: str,
    idx: int,
    W: int,
    H: int,
    fill_mode: str,
    fill_x: float = 0.5,
    fill_y: float = 0.5,
) -> tuple[list[str], str]:
    """Scale + fill a video stream to WxH with blur-pad, cover-crop, or letterbox."""
    if fill_mode == "cover":
        fx = max(0.0, min(1.0, float(fill_x)))
        fy = max(0.0, min(1.0, float(fill_y)))
        lines = [
            f"{src_label}scale=w='iw*sar':h=ih,setsar=1,"
            f"scale={W}:{H}:force_original_aspect_ratio=increase,"
            f"crop={W}:{H}:'max(0,(iw-{W})*{fx:.4f})':'max(0,(ih-{H})*{fy:.4f})',setsar=1[fit_{idx}]"
        ]
        return lines, f"[fit_{idx}]"
    if fill_mode == "blur":
        lines = [
            f"{src_label}scale=w='iw*sar':h=ih,setsar=1,split=2[bg_{idx}][fg_{idx}]",
            f"[bg_{idx}]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=20:2[bgb_{idx}]",
            f"[fg_{idx}]scale={W}:{H}:force_original_aspect_ratio=decrease:force_divisible_by=2[fgb_{idx}]",
            f"[bgb_{idx}][fgb_{idx}]overlay=(W-w)/2:(H-h)/2,setsar=1[fit_{idx}]",
        ]
        return lines, f"[fit_{idx}]"
    lines = [
        f"{src_label}scale=w='iw*sar':h=ih,setsar=1,"
        f"scale={W}:{H}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
        f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1[fit_{idx}]"
    ]
    return lines, f"[fit_{idx}]"


def verify_export_ffprobe(out_path: Path, planned_duration: float, fps: int = STUDIO_FPS) -> ExportVerification:
    """3-check post-export ffprobe gate:
    1. Valid container (exists, size > 0, format parses).
    2. Video + audio streams both present with valid dimensions.
    3. Output duration within tolerance of planned duration.
    """
    if not out_path.is_file() or out_path.stat().st_size <= 0:
        raise StudioRenderError("렌더 결과 파일이 비어 있습니다.")

    proc = subprocess.run(
        [
            ffprobe_bin(),
            "-v", "error",
            "-show_streams",
            "-show_format",
            "-of", "json",
            str(out_path),
        ],
        capture_output=True,
        text=True,
        timeout=25,
        check=False,
    )
    if proc.returncode != 0:
        logger.warning("Studio output ffprobe failed for %s: %s", out_path, (proc.stderr or "").strip()[:2000])
        raise StudioRenderError("출력 파일 검증에 실패했습니다.")

    info = json.loads(proc.stdout or "{}")
    streams = info.get("streams") or []
    fmt = info.get("format") or {}

    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if v is None or a is None:
        raise StudioRenderError("출력 파일에 비디오 또는 오디오 스트림이 누락되었습니다.")

    w = int(v.get("width") or 0)
    h = int(v.get("height") or 0)
    if w <= 0 or h <= 0:
        raise StudioRenderError("출력 파일의 해상도가 올바르지 않습니다.")

    vdur = _safe_float(v.get("duration")) or _safe_float(fmt.get("duration"))
    tol = max(0.35, 3.0 / max(1, fps))
    if planned_duration > 0 and abs(vdur - planned_duration) > tol:
        raise StudioRenderError(
            f"출력 길이 검증 실패 (예상 {planned_duration:.2f}s, 실제 {vdur:.2f}s)"
        )

    fps_raw = str(v.get("avg_frame_rate") or f"{fps}/1")
    out_fps = float(fps)
    if "/" in fps_raw:
        num, den = fps_raw.split("/", 1)
        dn = _safe_float(den)
        if dn > 0:
            out_fps = _safe_float(num) / dn

    return ExportVerification(
        width=w,
        height=h,
        fps=round(out_fps, 2),
        video_codec=str(v.get("codec_name") or "h264"),
        audio_codec=str(a.get("codec_name") or "aac"),
        duration_sec=round(vdur, 3),
        size_bytes=out_path.stat().st_size,
    )






def _try_prerender_concat(
    *,
    clips: list[dict[str, Any]],
    audio_clips: list[dict[str, Any]],
    overlays: list[dict[str, Any]] | None = None,
    bgm_ducking: bool,
    original_volume: float,
    work_dir: Path,
    out_path: Path,
    on_progress: Optional[Callable[[int], None]] = None,
    should_cancel: Optional[Callable[[], bool]] = None,
    on_process: Optional[Callable[[Optional["subprocess.Popen[str]"]], None]] = None,
) -> Optional[ExportVerification]:
    """Sub-second concat (-c copy) when every clip already has a valid pre-rendered segment."""
    if not clips or audio_clips or overlays or bgm_ducking or abs(float(original_volume) - 1.0) > 0.01:
        return None
    seg_paths: list[Path] = []
    for c in clips:
        tr = str(c.get("transition") or "cut").lower()
        if tr not in ("", "cut", "none"):
            return None
        pp = c.get("prerendered_path")
        if not pp:
            return None
        p = Path(str(pp))
        if not p.exists() or p.stat().st_size == 0:
            return None
        seg_paths.append(p)
    work_dir.mkdir(parents=True, exist_ok=True)
    try:
        if len(seg_paths) == 1:
            shutil.copy2(seg_paths[0], out_path)
        else:
            list_file = work_dir / "prerender_concat.txt"
            list_file.write_text(
                "\n".join(f"file '{sp.resolve().as_posix()}'" for sp in seg_paths) + "\n",
                encoding="utf-8",
            )
            cmd = [
                ffmpeg_bin(), "-y", "-v", "error",
                "-f", "concat", "-safe", "0",
                "-i", str(list_file),
                "-c", "copy",
                "-fps_mode", "cfr", "-video_track_timescale", "30000", "-movflags", "+faststart",
                str(out_path),
            ]
            proc = run_cancellable(
                cmd,
                timeout=60,
                should_cancel=should_cancel,
                on_process=on_process,
            )
            if proc.returncode != 0:
                out_path.unlink(missing_ok=True)
                return None
        if on_progress:
            on_progress(95)
        expected_dur = sum(max(0.0, probe_media(sp).duration) for sp in seg_paths)
        ver = verify_export_ffprobe(out_path, expected_dur)
        if on_progress:
            on_progress(100)
        return ver
    except StudioRenderCanceled:
        out_path.unlink(missing_ok=True)
        raise
    except Exception:
        out_path.unlink(missing_ok=True)
        return None


_HEVC_NVENC_LOCK = threading.Lock()
_HEVC_NVENC_CACHED: Optional[bool] = None


def detect_hevc_nvenc_available() -> bool:
    """Probe whether hevc_nvenc works on this host (cached once per process)."""
    global _HEVC_NVENC_CACHED
    with _HEVC_NVENC_LOCK:
        if _HEVC_NVENC_CACHED is not None:
            return _HEVC_NVENC_CACHED
        try:
            proc = subprocess.run(
                [
                    ffmpeg_bin(), "-hide_banner", "-v", "error",
                    "-f", "lavfi", "-i", "color=c=black:s=256x256:d=0.1",
                    "-c:v", "hevc_nvenc", *nvenc_gpu_args(), "-f", "null", "-",
                ],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            _HEVC_NVENC_CACHED = proc.returncode == 0
        except Exception:
            _HEVC_NVENC_CACHED = False
        return _HEVC_NVENC_CACHED


def resolve_export_fps(fps_opt: str | int | float | None, probes: list[MediaProbe]) -> int:
    """Resolve export FPS from user option ('original'|'24'|'30'|'60'|int 1..120) and source probes."""
    if isinstance(fps_opt, bool):
        raise ValueError("fps는 불리언일 수 없습니다.")
    if isinstance(fps_opt, (int, float)):
        v = int(round(float(fps_opt)))
        return max(MIN_STUDIO_FPS, min(MAX_STUDIO_FPS, v))
    raw = str(fps_opt or "original").strip().lower()
    if raw in ("", "original", "auto", "source"):
        vid_fps = [p.fps for p in probes if not p.is_image and p.fps >= 1.0]
        if not vid_fps:
            return STUDIO_FPS
        best = int(round(max(vid_fps)))
        return max(24, min(60, best))
    if raw.isdigit():
        return max(MIN_STUDIO_FPS, min(MAX_STUDIO_FPS, int(raw)))
    return STUDIO_FPS


def estimate_studio_export_bytes(
    *,
    duration_sec: float,
    width: int,
    height: int,
    fps: int,
    codec: str = "h264",
    quality: str = "standard",
    has_audio: bool = True,
) -> dict[str, Any]:
    """Estimate output MP4 size in bytes/MB from resolution, FPS, codec, and quality preset."""
    dur = max(0.1, float(duration_sec))
    w = max(64, min(MAX_STUDIO_DIM, int(width)))
    h = max(64, min(MAX_STUDIO_DIM, int(height)))
    f = max(MIN_STUDIO_FPS, min(MAX_STUDIO_FPS, int(fps)))
    c = "hevc" if str(codec or "h264").lower() == "hevc" else "h264"
    q = str(quality or "standard").lower()
    if q not in ("high", "standard", "compact"):
        q = "standard"

    base_bpp = {"high": 0.14, "standard": 0.09, "compact": 0.05}[q]
    codec_mult = 0.62 if c == "hevc" else 1.0
    eff_fps = 30.0 * ((f / 30.0) ** 0.72)
    video_bps = w * h * eff_fps * base_bpp * codec_mult
    video_kbps = max(250.0, min(80000.0, video_bps / 1000.0))
    audio_kbps = 192.0 if has_audio else 0.0
    total_bytes = int(round(((video_kbps + audio_kbps) * 1000.0 / 8.0) * dur * 1.02))
    return {
        "estimated_bytes": total_bytes,
        "estimated_mb": round(total_bytes / (1024.0 * 1024.0), 2),
        "video_kbps": int(round(video_kbps)),
        "audio_kbps": int(round(audio_kbps)),
        "width": w,
        "height": h,
        "fps": f,
        "codec": c,
        "quality": q,
    }




# Public aliases for cross-module use
atempo_chain = _atempo_chain
cap_canvas = _cap_canvas
even = _even
fit_filter = _fit_filter
has_clip_transform = _has_clip_transform
is_keyframe_aligned = _is_keyframe_aligned
transform_filter = _transform_filter
try_prerender_concat = _try_prerender_concat

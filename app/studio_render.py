"""KeepPlay v1.1.0 — Cross-platform FFmpeg + Pillow Studio Render Engine.

Zero-failure multi-clip render pipeline:
  1. Probe every source clip (video/photo/audio) via ffprobe.
  2. Render 1-line Korean-safe subtitle/title overlays as transparent RGBA PNGs via Pillow.
  3. Normalize every video/photo clip to one canvas (W x H, SAR 1:1, 30fps, yuv420p, AVTB)
     with either blur-pad ("blur") or letterbox ("letterbox") orientation fill.
  4. Guarantee every video/photo clip has a 48kHz stereo audio stream of exact frame duration.
  5. Join clips pairwise (cut / crossfade / fade_black) and mix BGM track with
     optional afade in/out and sidechaincompress auto-ducking.
  6. Encode with h264_nvenc when available (automatic fallback to libx264 -preset veryfast -crf 20).
  7. Run 3-check post-export ffprobe gate before accepting the output file.
"""

from __future__ import annotations

import json
import logging
import math
import os
import platform
import signal
import time
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional


class StudioRenderCanceled(Exception):
    """Raised when the user cancels a Studio export while FFmpeg is running."""


def terminate_process_tree(proc: "subprocess.Popen[str]") -> None:
    """Stop FFmpeg and its children: SIGTERM -> SIGKILL on the POSIX process group."""
    if proc.poll() is not None:
        return
    if os.name != "nt":
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            proc.wait(timeout=2.0)
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    else:
        proc.kill()
    try:
        proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        pass


def run_cancellable(
    cmd: list[str],
    *,
    timeout: float,
    should_cancel: Optional[Callable[[], bool]] = None,
    on_process: Optional[Callable[[Optional["subprocess.Popen[str]"]], None]] = None,
) -> subprocess.CompletedProcess:
    """Run FFmpeg in its own session so a cancel can kill the whole process group."""
    kwargs: dict[str, Any] = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "text": True}
    if os.name != "nt":
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)
    if on_process:
        on_process(proc)
    started = time.monotonic()
    try:
        while True:
            try:
                out, err = proc.communicate(timeout=0.25)
                return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
            except subprocess.TimeoutExpired:
                if should_cancel and should_cancel():
                    terminate_process_tree(proc)
                    proc.communicate()
                    raise StudioRenderCanceled()
                if time.monotonic() - started > timeout:
                    terminate_process_tree(proc)
                    proc.communicate()
                    raise subprocess.TimeoutExpired(cmd, timeout)
    finally:
        if on_process:
            on_process(None)

from PIL import Image, ImageDraw, ImageFont

from .editor import detect_nvenc_available

logger = logging.getLogger("vaultplay.studio_render")

STUDIO_FPS = 30
STUDIO_AR = 48000
STUDIO_FFMPEG_TIMEOUT_SEC = 600


class StudioRenderError(RuntimeError):
    """Raised when FFmpeg rendering or post-export verification fails."""


@dataclass(frozen=True)
class MediaProbe:
    path: Path
    has_video: bool
    has_audio: bool
    width: int
    height: int
    duration: float
    is_image: bool


@dataclass(frozen=True)
class ExportVerification:
    width: int
    height: int
    fps: float
    video_codec: str
    audio_codec: str
    duration_sec: float
    size_bytes: int


def find_korean_font() -> Optional[Path]:
    """Find a cross-platform Korean-capable TrueType/OpenType font (Linux/macOS/Windows)."""
    env_font = os.environ.get("KEEPPLAY_SUBTITLE_FONT", "").strip()
    candidates: list[Path] = []
    if env_font:
        candidates.append(Path(env_font))

    system = platform.system().lower()
    if system == "darwin":
        candidates.extend([
            Path("/System/Library/Fonts/AppleSDGothicNeo.ttc"),
            Path("/System/Library/Fonts/Supplemental/AppleGothic.ttf"),
            Path("/Library/Fonts/NanumGothicBold.ttf"),
            Path("/Library/Fonts/NotoSansKR-Bold.otf"),
        ])
    elif system == "windows":
        win_dir = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
        candidates.extend([
            win_dir / "malgunbd.ttf",
            win_dir / "malgun.ttf",
            win_dir / "gulim.ttc",
            win_dir / "arialbd.ttf",
        ])
    else:
        candidates.extend([
            Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"),
            Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
            Path("/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc"),
            Path("/usr/share/fonts/truetype/nanum/NanumGothicBold.ttf"),
            Path("/usr/share/fonts/truetype/nanum/NanumGothic.ttf"),
            Path("/usr/share/fonts/truetype/sand-box/google/Nanum Gothic/NanumGothic-Bold.ttf"),
            Path("/usr/share/fonts/truetype/sand-box/google/Gothic A1/GothicA1-Bold.ttf"),
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
        ])

    # Cross-platform fallback scan
    for p in candidates:
        try:
            if p.is_file():
                return p
        except OSError:
            continue
    return None


def render_subtitle_png(
    *,
    text: str,
    canvas_w: int,
    canvas_h: int,
    position: str,
    size: str,
    out_path: Path,
) -> Path:
    """Render a 1-line subtitle/title pill as a transparent RGBA PNG using Pillow."""
    clean = " ".join((text or "").splitlines()).strip()[:120]
    img = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
    if not clean:
        img.save(out_path, format="PNG")
        return out_path

    draw = ImageDraw.Draw(img)
    base_dim = min(canvas_w, canvas_h)
    size_scale = {"small": 0.040, "medium": 0.056, "large": 0.074}.get(size, 0.056)
    font_px = max(20, min(96, int(round(base_dim * size_scale))))

    font_path = find_korean_font()
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont
    if font_path is not None:
        try:
            font = ImageFont.truetype(str(font_path), font_px)
        except OSError:
            font = ImageFont.load_default()
    else:
        font = ImageFont.load_default()

    # Shrink font if line exceeds 86% of canvas width
    max_text_w = int(canvas_w * 0.86)
    while font_px > 18 and font_path is not None:
        bbox = draw.textbbox((0, 0), clean, font=font)
        tw = bbox[2] - bbox[0]
        if tw <= max_text_w:
            break
        font_px = max(18, int(font_px * 0.88))
        try:
            font = ImageFont.truetype(str(font_path), font_px)
        except OSError:
            break

    bbox = draw.textbbox((0, 0), clean, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]

    pad_x = max(20, int(round(font_px * 0.65)))
    pad_y = max(10, int(round(font_px * 0.34)))
    pill_w = min(canvas_w - 24, tw + pad_x * 2)
    pill_h = th + pad_y * 2
    pill_x = (canvas_w - pill_w) // 2

    if position == "top":
        pill_y = int(round(canvas_h * 0.07))
    elif position == "center":
        pill_y = (canvas_h - pill_h) // 2
    else:
        pill_y = canvas_h - pill_h - int(round(canvas_h * 0.08))

    radius = min(pill_h // 2, max(14, int(round(font_px * 0.45))))
    draw.rounded_rectangle(
        [pill_x, pill_y, pill_x + pill_w, pill_y + pill_h],
        radius=radius,
        fill=(15, 23, 42, 188),
    )

    text_x = pill_x + (pill_w - tw) // 2 - bbox[0]
    text_y = pill_y + (pill_h - th) // 2 - bbox[1]
    # Subtle drop shadow for legibility
    draw.text((text_x, text_y + 2), clean, font=font, fill=(0, 0, 0, 140))
    draw.text((text_x, text_y), clean, font=font, fill=(255, 255, 255, 255))

    img.save(out_path, format="PNG")
    return out_path


def probe_media(path: Path, *, is_image_hint: bool = False) -> MediaProbe:
    """Inspect a local decrypted media file using ffprobe."""
    proc = subprocess.run(
        [
            "ffprobe",
            "-v", "error",
            "-show_streams",
            "-show_format",
            "-of", "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=25,
        check=False,
    )
    if proc.returncode != 0:
        logger.warning("Studio ffprobe failed for %s: %s", path, (proc.stderr or "").strip()[:2000])
        raise StudioRenderError("미디어를 분석하지 못했습니다.")
    info = json.loads(proc.stdout or "{}")
    streams = info.get("streams") or []
    fmt = info.get("format") or {}

    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)

    width = int(v.get("width") or 0) if v else 0
    height = int(v.get("height") or 0) if v else 0
    # Account for display rotation metadata (90/270 swaps effective W/H)
    if v:
        rot = 0
        for sd in v.get("side_data_list") or []:
            if "rotation" in sd:
                try:
                    rot = int(round(float(sd["rotation"])))
                except (TypeError, ValueError):
                    pass
        tags = v.get("tags") or {}
        if rot == 0 and "rotate" in tags:
            try:
                rot = int(round(float(tags["rotate"])))
            except (TypeError, ValueError):
                pass
        if abs(rot) % 180 == 90 and width > 0 and height > 0:
            width, height = height, width

    vcodec = str((v or {}).get("codec_name") or "").lower()
    fmt_name = str(fmt.get("format_name") or "").lower()
    is_image = bool(
        is_image_hint
        or vcodec in ("png", "mjpeg", "webp", "bmp", "gif", "tiff")
        and ("image2" in fmt_name or "png_pipe" in fmt_name or "jpeg_pipe" in fmt_name or "webp_pipe" in fmt_name or a is None and _safe_float((v or {}).get("duration")) <= 0.05)
    )

    dur = _safe_float((v or {}).get("duration")) or _safe_float((a or {}).get("duration")) or _safe_float(fmt.get("duration"))
    return MediaProbe(
        path=path,
        has_video=v is not None,
        has_audio=a is not None and not is_image,
        width=width,
        height=height,
        duration=max(0.0, dur),
        is_image=is_image,
    )


def _safe_float(val: Any) -> float:
    try:
        f = float(val)
        return f if math.isfinite(f) else 0.0
    except (TypeError, ValueError):
        return 0.0


def resolve_canvas(aspect_ratio: str, quality: str, first_w: int, first_h: int) -> tuple[int, int]:
    """Return even (width, height) target canvas dimensions."""
    high = quality == "high"
    if aspect_ratio == "16:9":
        return (1920, 1080) if high else (1280, 720)
    if aspect_ratio == "9:16":
        return (1080, 1920) if high else (720, 1280)
    # "auto"
    if first_h > first_w and first_w > 0:
        return (1080, 1920) if high else (720, 1280)
    return (1920, 1080) if high else (1280, 720)


def _atempo_chain(speed: float) -> str:
    parts: list[str] = []
    s = max(0.25, min(4.0, float(speed)))
    while s < 0.5:
        parts.append("atempo=0.5")
        s /= 0.5
    while s > 2.0:
        parts.append("atempo=2.0")
        s /= 2.0
    parts.append(f"atempo={s:.6f}")
    return ",".join(parts)


def _fit_filter(src_label: str, idx: int, W: int, H: int, fill_mode: str) -> tuple[list[str], str]:
    """Scale + fill a video stream to WxH with blur-pad or letterbox."""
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
            "ffprobe",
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


def render_studio_project(
    *,
    clips: list[dict[str, Any]],
    audio_clips: list[dict[str, Any]],
    aspect_ratio: str,
    fill_mode: str,
    bgm_ducking: bool,
    original_volume: float,
    bgm_volume: float,
    quality: str,
    work_dir: Path,
    out_path: Path,
    threads: int = 2,
    on_progress: Optional[Callable[[int], None]] = None,
    should_cancel: Optional[Callable[[], bool]] = None,
    on_process: Optional[Callable[[Optional["subprocess.Popen[str]"]], None]] = None,
) -> ExportVerification:
    """Build filtergraph, run FFmpeg (NVENC with libx264 fallback), and pass 3-check ffprobe gate."""
    if not clips:
        raise StudioRenderError("영상 또는 사진 클립이 최소 1개 필요합니다.")

    probes: list[MediaProbe] = []
    for c in clips:
        probes.append(probe_media(Path(c["path"]), is_image_hint=bool(c.get("is_image"))))

    W, H = resolve_canvas(aspect_ratio, quality, probes[0].width, probes[0].height)
    fps = STUDIO_FPS

    inputs: list[str] = []
    graph: list[str] = []
    input_idx = 0

    # 1. Register video/photo clip inputs
    clip_input_indices: list[int] = []
    durs: list[float] = []
    frames_list: list[int] = []

    for i, (c, p) in enumerate(zip(clips, probes)):
        if p.is_image:
            dur = max(1.0, min(30.0, float(c.get("photo_duration") or 3.0)))
            frames = max(1, int(round(dur * fps)))
            d = frames / fps
            if c.get("gentle_zoom"):
                # Single-frame image fed into zoompan for smooth zoom
                inputs.extend(["-i", str(p.path)])
            else:
                inputs.extend(["-loop", "1", "-framerate", str(fps), "-t", f"{d + 0.5:.3f}", "-i", str(p.path)])
        else:
            src_dur = p.duration if p.duration > 0 else max(0.2, float(c.get("out_sec") or 1.0))
            in_s = max(0.0, min(float(c.get("in_sec") or 0.0), max(0.0, src_dur - 0.1)))
            raw_out = float(c.get("out_sec") or src_dur)
            out_s = min(src_dur, max(in_s + 0.1, raw_out))
            speed = max(0.5, min(2.0, float(c.get("speed") or 1.0)))
            src_len = max(0.1, out_s - in_s)
            frames = max(1, int(round(src_len / speed * fps)))
            d = frames / fps
            c["_eff_in"] = in_s
            c["_eff_out"] = out_s
            c["_eff_speed"] = speed
            inputs.extend(["-i", str(p.path)])

        clip_input_indices.append(input_idx)
        durs.append(d)
        frames_list.append(frames)
        input_idx += 1

    # 2. Register audio (BGM) clip inputs
    bgm_input_indices: list[int] = []
    bgm_probes: list[MediaProbe] = []
    for b in audio_clips:
        bp = probe_media(Path(b["path"]), is_image_hint=False)
        if not bp.has_audio:
            raise StudioRenderError("오디오 트랙에 소리가 없는 파일이 포함되었습니다.")
        bgm_probes.append(bp)
        inputs.extend(["-i", str(bp.path)])
        bgm_input_indices.append(input_idx)
        input_idx += 1

    # 3. Render Pillow transparent subtitle PNGs & register as inputs
    sub_input_indices: dict[int, int] = {}
    for i, c in enumerate(clips):
        sub = c.get("subtitle")
        if isinstance(sub, dict) and str(sub.get("text") or "").strip():
            png_path = work_dir / f"sub_{i}.png"
            render_subtitle_png(
                text=str(sub.get("text") or ""),
                canvas_w=W,
                canvas_h=H,
                position=str(sub.get("position") or "bottom"),
                size=str(sub.get("size") or "medium"),
                out_path=png_path,
            )
            inputs.extend(["-i", str(png_path)])
            sub_input_indices[i] = input_idx
            input_idx += 1

    if on_progress:
        on_progress(15)

    # 4. Per-clip video + audio normalization chains
    for i, (c, p, in_idx, d, frames) in enumerate(zip(clips, probes, clip_input_indices, durs, frames_list)):
        if p.is_image:
            fit_lines, fit_lbl = _fit_filter(f"[{in_idx}:v]", i, W, H, fill_mode)
            graph.extend(fit_lines)
            if c.get("gentle_zoom"):
                # Smooth 8% zoom-in over the photo's exact frame count
                graph.append(
                    f"{fit_lbl}zoompan=z='1+0.08*on/{max(1, frames)}':d={frames}:"
                    f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={W}x{H}:fps={fps},"
                    f"format=yuv420p,setsar=1,trim=end_frame={frames},setpts=PTS-STARTPTS,settb=AVTB[vbase_{i}]"
                )
            else:
                graph.append(
                    f"{fit_lbl}fps={fps},format=yuv420p,"
                    f"tpad=stop_mode=clone:stop_duration=1,trim=end_frame={frames},setpts=PTS-STARTPTS,settb=AVTB[vbase_{i}]"
                )
        else:
            in_s = c["_eff_in"]
            out_s = c["_eff_out"]
            speed = c["_eff_speed"]
            graph.append(
                f"[{in_idx}:v]trim=start={in_s:.6f}:end={out_s:.6f},setpts=(PTS-STARTPTS)/{speed:.6f}[vtrim_{i}]"
            )
            fit_lines, fit_lbl = _fit_filter(f"[vtrim_{i}]", i, W, H, fill_mode)
            graph.extend(fit_lines)
            graph.append(
                f"{fit_lbl}fps={fps},format=yuv420p,"
                f"tpad=stop_mode=clone:stop_duration=1,trim=end_frame={frames},setpts=PTS-STARTPTS,settb=AVTB[vbase_{i}]"
            )

        if i in sub_input_indices:
            sidx = sub_input_indices[i]
            graph.append(
                f"[vbase_{i}][{sidx}:v]overlay=0:0:format=auto:eof_action=repeat,fps={fps},format=yuv420p,settb=AVTB[v{i}]"
            )
        else:
            graph.append(f"[vbase_{i}]fps={fps},format=yuv420p,settb=AVTB[v{i}]")

        # Audio stream matching exact clip duration
        vol = 0.0 if c.get("muted") else max(0.0, min(2.0, float(c.get("volume", 1.0))))
        if p.has_audio and not p.is_image:
            in_s = c["_eff_in"]
            out_s = c["_eff_out"]
            speed = c["_eff_speed"]
            graph.append(
                f"[{in_idx}:a]atrim=start={in_s:.6f}:end={out_s:.6f},asetpts=PTS-STARTPTS,"
                f"{_atempo_chain(speed)},aresample={STUDIO_AR},"
                f"aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"volume={vol:.4f},apad,atrim=duration={d:.6f},asetpts=PTS-STARTPTS[a{i}]"
            )
        else:
            graph.append(
                f"anullsrc=channel_layout=stereo:sample_rate={STUDIO_AR},"
                f"atrim=duration={d:.6f},aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"asetpts=PTS-STARTPTS[a{i}]"
            )

    # 5. Pairwise video/audio joins with transitions
    cur_v, cur_a, cur_len = "[v0]", "[a0]", durs[0]
    for k in range(1, len(clips)):
        prev_c = clips[k - 1]
        tr_type = str(prev_c.get("transition") or "cut")
        tr_dur = float(prev_c.get("transition_duration") or 0.0) if tr_type != "cut" else 0.0
        # Clamp transition so it never exceeds half of either neighbor clip
        tr_dur = min(tr_dur, durs[k - 1] / 2.0, durs[k] / 2.0)
        tr_dur = round(tr_dur * fps) / fps
        nv, na = f"[cv{k}]", f"[ca{k}]"
        if tr_dur <= 0.0 or tr_type == "cut":
            graph.append(f"{cur_v}[v{k}]concat=n=2:v=1:a=0,fps={fps},settb=AVTB{nv}")
            graph.append(f"{cur_a}[a{k}]concat=n=2:v=0:a=1{na}")
            cur_len = cur_len + durs[k]
        else:
            offset = max(0.0, cur_len - tr_dur)
            xfade_name = "fadeblack" if tr_type == "fade_black" else "fade"
            graph.append(
                f"{cur_v}[v{k}]xfade=transition={xfade_name}:duration={tr_dur:.6f}:offset={offset:.6f},fps={fps},settb=AVTB{nv}"
            )
            graph.append(f"{cur_a}[a{k}]acrossfade=d={tr_dur:.6f}:c1=tri:c2=tri{na}")
            cur_len = offset + durs[k]
        cur_v, cur_a = nv, na

    total_dur = cur_len

    # 6. BGM track normalization, sequential join, fade in/out, and optional auto-ducking
    orig_vol = max(0.0, min(2.0, float(original_volume)))
    bgm_master_vol = max(0.0, min(2.0, float(bgm_volume)))
    graph.append(f"{cur_a}volume={orig_vol:.4f},atrim=duration={total_dur:.6f},asetpts=PTS-STARTPTS[orig]")

    if audio_clips:
        bgm_durs: list[float] = []
        for j, (b, bp, bidx) in enumerate(zip(audio_clips, bgm_probes, bgm_input_indices)):
            b_src_dur = bp.duration if bp.duration > 0 else max(0.5, float(b.get("out_sec") or 1.0))
            b_in = max(0.0, min(float(b.get("in_sec") or 0.0), max(0.0, b_src_dur - 0.1)))
            b_out = min(b_src_dur, max(b_in + 0.1, float(b.get("out_sec") or b_src_dur)))
            seg = max(0.1, b_out - b_in)
            bgm_durs.append(seg)
            b_vol = 0.0 if b.get("muted") else max(0.0, min(2.0, float(b.get("volume", 1.0)))) * bgm_master_vol
            fi = max(0.0, min(float(b.get("fade_in") or 0.0), seg / 2.0))
            fo = max(0.0, min(float(b.get("fade_out") or 0.0), seg / 2.0))
            chain = (
                f"[{bidx}:a]atrim=start={b_in:.6f}:end={b_out:.6f},asetpts=PTS-STARTPTS,"
                f"aresample={STUDIO_AR},aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"volume={b_vol:.4f}"
            )
            if fi > 0.01:
                chain += f",afade=t=in:st=0:d={fi:.4f}"
            if fo > 0.01:
                chain += f",afade=t=out:st={max(0.0, seg - fo):.4f}:d={fo:.4f}"
            graph.append(f"{chain}[b{j}]")

        cur_b = "[b0]"
        for j in range(1, len(audio_clips)):
            prev_b = audio_clips[j - 1]
            btr = str(prev_b.get("transition") or "cut")
            btd = float(prev_b.get("transition_duration") or 0.0) if btr != "cut" else 0.0
            btd = min(btd, bgm_durs[j - 1] / 2.0, bgm_durs[j] / 2.0)
            nb = f"[cb{j}]"
            if btd > 0.05 and btr != "cut":
                graph.append(f"{cur_b}[b{j}]acrossfade=d={btd:.6f}:c1=tri:c2=tri{nb}")
            else:
                graph.append(f"{cur_b}[b{j}]concat=n=2:v=0:a=1{nb}")
            cur_b = nb

        graph.append(f"{cur_b}apad,atrim=duration={total_dur:.6f},asetpts=PTS-STARTPTS[bgm_all]")

        if bgm_ducking:
            graph.append("[orig]asplit=2[orig_mix][orig_sc]")
            graph.append(
                "[bgm_all][orig_sc]sidechaincompress=threshold=0.03:ratio=6:attack=25:release=350:makeup=1[bgm_duck]"
            )
            graph.append(
                f"[orig_mix][bgm_duck]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
                f"atrim=duration={total_dur:.6f}[amixed]"
            )
        else:
            graph.append(
                f"[orig][bgm_all]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
                f"atrim=duration={total_dur:.6f}[amixed]"
            )
        out_a = "[amixed]"
    else:
        out_a = "[orig]"

    filter_complex = ";".join(graph)
    if on_progress:
        on_progress(30)

    # 7. Run FFmpeg with NVENC if available, else automatic libx264 fallback
    use_nvenc = detect_nvenc_available()
    encoders_to_try = ["h264_nvenc", "libx264"] if use_nvenc else ["libx264"]
    last_err = ""

    for enc in encoders_to_try:
        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-v", "error",
            "-y",
            *inputs,
            "-filter_complex", filter_complex,
            "-map", cur_v,
            "-map", out_a,
            "-c:v", enc,
        ]
        if enc == "h264_nvenc":
            cmd.extend(["-preset", "p4", "-cq", "22"])
        else:
            cmd.extend(["-preset", "veryfast", "-crf", "20", "-threads", str(max(1, threads))])
        cmd.extend([
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            "-b:a", "192k",
            "-ar", str(STUDIO_AR),
            "-movflags", "+faststart",
            str(out_path),
        ])
        if should_cancel and should_cancel():
            raise StudioRenderCanceled()
        try:
            proc = run_cancellable(
                cmd,
                timeout=STUDIO_FFMPEG_TIMEOUT_SEC,
                should_cancel=should_cancel,
                on_process=on_process,
            )
        except subprocess.TimeoutExpired as exc:
            raise StudioRenderError("영상 내보내기 시간이 초과되었습니다.") from exc

        if proc.returncode == 0:
            break
        last_err = (proc.stderr or "").strip()[-400:]
        logger.warning("Studio FFmpeg (%s) failed: %s", enc, last_err)
    else:
        raise StudioRenderError("영상 렌더링에 실패했습니다. 클립을 확인한 뒤 다시 시도해 주세요.")

    if on_progress:
        on_progress(85)

    # 8. 3-check post-export ffprobe gate
    verification = verify_export_ffprobe(out_path, total_dur, fps=fps)
    if on_progress:
        on_progress(95)
    return verification

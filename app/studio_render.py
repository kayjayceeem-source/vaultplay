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
import shutil
import signal
import time
import subprocess
import threading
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

from .color_blur import (
    build_ffmpeg_color_filters,
    build_ffmpeg_timed_blur_chain,
    is_neutral_color,
)

from .editor import detect_nvenc_available

logger = logging.getLogger("vaultplay.studio_render")

STUDIO_FPS = 30
MIN_STUDIO_FPS = 1
MAX_STUDIO_FPS = 120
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
    video_codec: str = ""
    audio_codec: str = ""
    fps: float = 0.0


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


def _parse_hex_color(color: str) -> tuple[int, int, int]:
    raw = str(color or "").strip()
    if len(raw) == 7 and raw[0] == "#":
        try:
            return (int(raw[1:3], 16), int(raw[3:5], 16), int(raw[5:7], 16))
        except ValueError:
            pass
    return (255, 255, 255)


def render_text_overlay_png(
    *,
    text: str,
    canvas_w: int,
    canvas_h: int,
    x: float,
    y: float,
    scale: float,
    out_path: Path,
    color: str = "#ffffff",
    opacity: float = 1.0,
) -> Path:
    """Render a freely positioned & scaled text overlay onto a transparent RGBA canvas."""
    clean = " ".join((text or "").splitlines()).strip()[:160]
    img = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
    if not clean:
        img.save(out_path, format="PNG")
        return out_path

    draw = ImageDraw.Draw(img)
    base_dim = min(canvas_w, canvas_h)
    clamped_scale = max(0.3, min(3.5, float(scale or 1.0)))
    font_px = max(16, min(220, int(round(base_dim * 0.056 * clamped_scale))))

    font_path = find_korean_font()
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont
    if font_path is not None:
        try:
            font = ImageFont.truetype(str(font_path), font_px)
        except OSError:
            font = ImageFont.load_default()
    else:
        font = ImageFont.load_default()

    max_text_w = int(canvas_w * 0.92)
    while font_px > 16 and font_path is not None:
        bbox = draw.textbbox((0, 0), clean, font=font)
        if (bbox[2] - bbox[0]) <= max_text_w:
            break
        font_px = max(16, int(font_px * 0.90))
        try:
            font = ImageFont.truetype(str(font_path), font_px)
        except OSError:
            break

    bbox = draw.textbbox((0, 0), clean, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    pad_x = max(14, int(round(font_px * 0.55)))
    pad_y = max(8, int(round(font_px * 0.30)))
    pill_w = min(canvas_w - 8, tw + pad_x * 2)
    pill_h = min(canvas_h - 8, th + pad_y * 2)

    cx = max(0.0, min(1.0, float(x))) * canvas_w
    cy = max(0.0, min(1.0, float(y))) * canvas_h
    pill_x = max(4, min(canvas_w - pill_w - 4, int(round(cx - pill_w / 2.0))))
    pill_y = max(4, min(canvas_h - pill_h - 4, int(round(cy - pill_h / 2.0))))

    radius = min(pill_h // 2, max(10, int(round(font_px * 0.40))))
    draw.rounded_rectangle(
        [pill_x, pill_y, pill_x + pill_w, pill_y + pill_h],
        radius=radius,
        fill=(15, 23, 42, 188),
    )
    text_x = pill_x + (pill_w - tw) // 2 - bbox[0]
    text_y = pill_y + (pill_h - th) // 2 - bbox[1]
    rgb = _parse_hex_color(color)
    draw.text((text_x, text_y + 2), clean, font=font, fill=(0, 0, 0, 150))
    draw.text((text_x, text_y), clean, font=font, fill=rgb + (255,))

    op = max(0.05, min(1.0, float(opacity if opacity is not None else 1.0)))
    if op < 0.999:
        alpha = img.getchannel("A").point(lambda a: int(round(a * op)))
        img.putalpha(alpha)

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
    src_fps = 0.0
    if v and not is_image:
        for rate_key in ("avg_frame_rate", "r_frame_rate"):
            raw_r = str(v.get(rate_key) or "")
            if "/" in raw_r:
                n_s, d_s = raw_r.split("/", 1)
                dn = _safe_float(d_s)
                if dn > 0:
                    cand = _safe_float(n_s) / dn
                    if 1.0 <= cand <= 240.0:
                        src_fps = cand
                        break
            else:
                cand = _safe_float(raw_r)
                if 1.0 <= cand <= 240.0:
                    src_fps = cand
                    break
    acodec = str((a or {}).get("codec_name") or "").lower()
    return MediaProbe(
        path=path,
        has_video=v is not None,
        has_audio=a is not None and not is_image,
        width=width,
        height=height,
        duration=max(0.0, dur),
        is_image=is_image,
        video_codec=vcodec,
        audio_codec=acodec,
        fps=src_fps,
    )


def _safe_float(val: Any) -> float:
    try:
        f = float(val)
        return f if math.isfinite(f) else 0.0
    except (TypeError, ValueError):
        return 0.0



MAX_CUT_RANGES_PER_CLIP = 50
MIN_REMAINING_CLIP_SEC = 0.05


def compute_kept_segments(
    in_sec: float,
    out_sec: float,
    cut_ranges: list[Any] | None,
    *,
    strict: bool = True,
) -> list[tuple[float, float]]:
    """Return sorted kept (start, end) sub-segments for [in_sec, out_sec] minus cut_ranges.

    Validates finiteness, ordering, bounds (when strict=True), max count, and ensures
    at least MIN_REMAINING_CLIP_SEC remains after subtracting all cut ranges.
    """
    if not (math.isfinite(in_sec) and math.isfinite(out_sec)):
        raise ValueError("클립 시작·종료 시간이 올바르지 않습니다.")
    if in_sec < 0.0 or out_sec <= in_sec:
        raise ValueError("클립 종료 시간은 시작 시간보다 커야 합니다.")
    if not cut_ranges:
        return [(in_sec, out_sec)]
    if len(cut_ranges) > MAX_CUT_RANGES_PER_CLIP:
        raise ValueError(f"클립당 중간 잘라내기 구간은 최대 {MAX_CUT_RANGES_PER_CLIP}개까지 가능합니다.")

    parsed: list[tuple[float, float]] = []
    eps = 1e-3
    for item in cut_ranges:
        if isinstance(item, dict):
            s_raw = item.get("start")
            e_raw = item.get("end")
        else:
            s_raw = getattr(item, "start", None)
            e_raw = getattr(item, "end", None)
        try:
            s = float(s_raw)
            e = float(e_raw)
        except (TypeError, ValueError) as exc:
            raise ValueError("잘라낼 구간 시간이 올바르지 않습니다.") from exc
        if not (math.isfinite(s) and math.isfinite(e)):
            raise ValueError("잘라낼 구간 시간이 올바르지 않습니다.")
        if e <= s:
            raise ValueError("잘라낼 구간의 종료 시간은 시작 시간보다 커야 합니다.")
        if strict:
            if s < in_sec - eps or e > out_sec + eps:
                raise ValueError("잘라낼 구간은 클립의 시작~종료 범위 안에 있어야 합니다.")
        s_clamped = max(in_sec, min(out_sec, s))
        e_clamped = max(in_sec, min(out_sec, e))
        if e_clamped > s_clamped + 1e-4:
            parsed.append((s_clamped, e_clamped))

    if not parsed:
        return [(in_sec, out_sec)]

    parsed.sort(key=lambda pair: (pair[0], pair[1]))
    merged: list[tuple[float, float]] = []
    for s, e in parsed:
        if merged and s <= merged[-1][1] + 1e-4:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))

    kept: list[tuple[float, float]] = []
    cursor = in_sec
    for s, e in merged:
        if s - cursor >= 0.02:
            kept.append((cursor, s))
        cursor = max(cursor, e)
    if out_sec - cursor >= 0.02:
        kept.append((cursor, out_sec))

    total_kept = sum(e - s for s, e in kept)
    if not kept or total_kept < MIN_REMAINING_CLIP_SEC:
        raise ValueError("잘라낸 뒤 남는 길이가 없습니다. 잘라낼 구간을 줄여 주세요.")
    return kept


def render_audio_cutout(
    *,
    src_path: Path,
    out_path: Path,
    in_sec: float = 0.0,
    out_sec: Optional[float] = None,
    cut_ranges: list[Any] | None = None,
    volume: float = 1.0,
    threads: int = 2,
    should_cancel: Optional[Callable[[], bool]] = None,
    on_process: Optional[Callable[[Optional["subprocess.Popen[str]"]], None]] = None,
) -> ExportVerification:
    """Render an audio-only clip (mp3/wav/m4a) with middle cut-out ranges via FFmpeg."""
    probe = probe_media(src_path, is_image_hint=False)
    if not probe.has_audio:
        raise StudioRenderError("오디오 스트림이 없는 파일입니다.")
    src_dur = probe.duration if probe.duration > 0 else max(0.2, float(out_sec or 1.0))
    eff_in = max(0.0, min(float(in_sec or 0.0), max(0.0, src_dur - 0.05)))
    eff_out = min(src_dur, float(out_sec)) if out_sec is not None else src_dur
    kept = compute_kept_segments(eff_in, eff_out, cut_ranges, strict=True)
    planned_dur = sum(e - s for s, e in kept)
    vol = max(0.0, min(2.0, float(volume)))

    graph: list[str] = []
    if len(kept) == 1:
        s0, e0 = kept[0]
        graph.append(
            f"[0:a]atrim=start={s0:.6f}:end={e0:.6f},asetpts=PTS-STARTPTS,"
            f"aresample={STUDIO_AR},aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"volume={vol:.4f}[aout]"
        )
    else:
        k = len(kept)
        split_lbls = "".join(f"[as_{m}]" for m in range(k))
        graph.append(f"[0:a]asplit={k}{split_lbls}")
        seg_lbls: list[str] = []
        for m, (sm, em) in enumerate(kept):
            graph.append(f"[as_{m}]atrim=start={sm:.6f}:end={em:.6f},asetpts=PTS-STARTPTS[aseg_{m}]")
            seg_lbls.append(f"[aseg_{m}]")
        graph.append(
            f"{''.join(seg_lbls)}concat=n={k}:v=0:a=1,asetpts=PTS-STARTPTS,"
            f"aresample={STUDIO_AR},aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"volume={vol:.4f}[aout]"
        )

    ext = out_path.suffix.lower()
    if ext == ".wav":
        codec_args = ["-c:a", "pcm_s16le", "-ar", str(STUDIO_AR)]
    elif ext == ".mp3":
        codec_args = ["-c:a", "libmp3lame", "-b:a", "192k", "-ar", str(STUDIO_AR)]
    else:
        codec_args = ["-c:a", "aac", "-b:a", "192k", "-ar", str(STUDIO_AR)]

    cmd = [
        "ffmpeg", "-hide_banner", "-v", "error", "-y",
        "-i", str(src_path),
        "-filter_complex", ";".join(graph),
        "-map", "[aout]",
        "-vn",
        *codec_args,
        "-threads", str(max(1, threads)),
        str(out_path),
    ]
    proc = run_cancellable(cmd, timeout=STUDIO_FFMPEG_TIMEOUT_SEC, should_cancel=should_cancel, on_process=on_process)
    if proc.returncode != 0:
        raise StudioRenderError("오디오 렌더링에 실패했습니다.")

    out_probe = probe_media(out_path, is_image_hint=False)
    if not out_probe.has_audio or out_probe.duration <= 0:
        raise StudioRenderError("출력 오디오 파일을 검증할 수 없습니다.")
    return ExportVerification(
        width=0,
        height=0,
        fps=0.0,
        video_codec="",
        audio_codec="pcm_s16le" if ext == ".wav" else ("mp3" if ext == ".mp3" else "aac"),
        duration_sec=round(out_probe.duration, 3),
        size_bytes=out_path.stat().st_size,
    )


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
        "ffprobe",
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
                "ffmpeg", "-y", "-v", "error",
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
                    "ffmpeg", "-hide_banner", "-v", "error",
                    "-f", "lavfi", "-i", "color=c=black:s=256x256:d=0.1",
                    "-c:v", "hevc_nvenc", "-f", "null", "-",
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


def _can_fast_cut(
    clips: list[dict[str, Any]],
    probes: list[MediaProbe],
    audio_clips: list[dict[str, Any]],
    aspect_ratio: str,
    bgm_ducking: bool,
    original_volume: float,
    overlays: list[dict[str, Any]] | None = None,
    resolution: str = "original",
    fps: str | int = "original",
    codec: str = "h264",
) -> bool:
    """True when export is a pure cut/trim/split/middle-cut eligible for stream-copy."""
    if not clips or audio_clips or overlays or bgm_ducking:
        return False
    if (resolution or "").lower() not in ("", "auto", "original"):
        return False
    if str(codec or "h264").lower() != "h264":
        return False
    if str(fps or "original").lower() not in ("", "original", "auto", "source"):
        return False
    if abs(float(original_volume) - 1.0) > 0.01:
        return False
    if aspect_ratio not in ("source", "original", "16:9"):
        return False
    first = probes[0]
    if first.is_image or not first.has_video or first.width <= 0 or first.height <= 0:
        return False
    if aspect_ratio == "16:9" and abs((first.width / max(1, first.height)) - (16.0 / 9.0)) > 0.05:
        return False
    for c, p in zip(clips, probes):
        if p.is_image or not p.has_video:
            return False
        if (p.width, p.height, p.has_audio, p.video_codec, p.audio_codec) != (
            first.width,
            first.height,
            first.has_audio,
            first.video_codec,
            first.audio_codec,
        ):
            return False
        if abs(float(c.get("speed") or 1.0) - 1.0) > 0.001:
            return False
        if bool(c.get("muted")):
            return False
        if abs(float(c.get("volume") if c.get("volume") is not None else 1.0) - 1.0) > 0.01:
            return False
        if c.get("subtitle") or _has_clip_transform(c):
            return False
        if not is_neutral_color(c.get("color")) or (c.get("timed_blurs") or []):
            return False
        tr = str(c.get("transition") or "cut").lower()
        if tr not in ("", "cut", "none"):
            return False
    return True


def _try_fast_cut_render(
    *,
    clips: list[dict[str, Any]],
    probes: list[MediaProbe],
    work_dir: Path,
    out_path: Path,
    on_progress: Optional[Callable[[int], None]] = None,
    should_cancel: Optional[Callable[[], bool]] = None,
    on_process: Optional[Callable[[Optional["subprocess.Popen[str]"]], None]] = None,
) -> Optional[ExportVerification]:
    """Attempt lossless stream-copy (-c copy) fast-cut export; return None to fall back."""
    segments: list[tuple[Path, float, float]] = []
    for c, p in zip(clips, probes):
        src_dur = p.duration if p.duration > 0 else max(0.2, float(c.get("out_sec") or 1.0))
        in_s = max(0.0, min(float(c.get("in_sec") or 0.0), max(0.0, src_dur - 0.1)))
        raw_out = float(c.get("out_sec") or src_dur)
        out_s = min(src_dur, max(in_s + 0.1, raw_out))
        cuts = c.get("cut_ranges") or []
        kept = compute_kept_segments(in_s, out_s, cuts)
        for seg_s, seg_e in kept:
            segments.append((p.path, seg_s, seg_e))
    if not segments:
        return None
    # Keyframe alignment gate: refuse stream-copy if any non-zero cut start isn't near a keyframe
    for src_p, seg_s, _seg_e in segments:
        if seg_s > 0.05 and not _is_keyframe_aligned(src_p, seg_s):
            return None
    expected_dur = sum(e - s for _, s, e in segments)
    fast_dir = work_dir / "fastcut"
    fast_dir.mkdir(parents=True, exist_ok=True)
    try:
        if len(segments) == 1:
            src_p, s0, e0 = segments[0]
            cmd = [
                "ffmpeg", "-y", "-v", "error",
                "-ss", f"{s0:.3f}", "-to", f"{e0:.3f}",
                "-i", str(src_p),
                "-c", "copy",
                "-avoid_negative_ts", "make_zero",
                "-movflags", "+faststart",
                str(out_path),
            ]
            proc = run_cancellable(cmd, timeout=60, should_cancel=should_cancel, on_process=on_process)
            if proc.returncode != 0:
                out_path.unlink(missing_ok=True)
                return None
        else:
            seg_files: list[Path] = []
            for idx, (src_p, s0, e0) in enumerate(segments):
                if should_cancel and should_cancel():
                    raise StudioRenderCanceled("사용자가 렌더링을 취소했습니다.")
                seg_out = fast_dir / f"seg_{idx:03d}.mp4"
                cmd = [
                    "ffmpeg", "-y", "-v", "error",
                    "-ss", f"{s0:.3f}", "-to", f"{e0:.3f}",
                    "-i", str(src_p),
                    "-c", "copy",
                    "-avoid_negative_ts", "make_zero",
                    str(seg_out),
                ]
                proc = run_cancellable(cmd, timeout=60, should_cancel=should_cancel, on_process=on_process)
                if proc.returncode != 0 or not seg_out.exists() or seg_out.stat().st_size == 0:
                    return None
                seg_files.append(seg_out)
            list_file = fast_dir / "concat.txt"
            list_file.write_text(
                "\n".join(f"file '{sf.resolve().as_posix()}'" for sf in seg_files) + "\n",
                encoding="utf-8",
            )
            first_p = probe_media(seg_files[0])
            cmd = [
                "ffmpeg", "-y", "-v", "error",
                "-f", "concat", "-safe", "0",
                "-i", str(list_file),
                "-c:v", "copy",
                "-video_track_timescale", "30000",
            ]
            if first_p.has_audio:
                cmd.extend(["-af", "aresample=async=1:first_pts=0", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"])
            else:
                cmd.append("-an")
            cmd.extend(["-movflags", "+faststart", str(out_path)])
            proc = run_cancellable(cmd, timeout=60, should_cancel=should_cancel, on_process=on_process)
            if proc.returncode != 0:
                out_path.unlink(missing_ok=True)
                return None

        if on_progress:
            on_progress(95)
        ver = verify_export_ffprobe(out_path, expected_dur)
        # Ensure keyframe-aligned copy didn't wildly distort duration; otherwise fall back to accurate re-encode
        if ver.duration_sec <= 0.05 or abs(ver.duration_sec - expected_dur) > max(1.5, expected_dur * 0.35):
            out_path.unlink(missing_ok=True)
            return None
        if on_progress:
            on_progress(100)
        return ver
    except StudioRenderCanceled:
        out_path.unlink(missing_ok=True)
        raise
    except Exception:
        out_path.unlink(missing_ok=True)
        return None


def render_studio_project(
    *,
    clips: list[dict[str, Any]],
    audio_clips: list[dict[str, Any]],
    overlays: list[dict[str, Any]] | None = None,
    aspect_ratio: str,
    fill_mode: str,
    bgm_ducking: bool,
    original_volume: float,
    bgm_volume: float,
    quality: str,
    resolution: str = "",
    fps: str | int = "original",
    codec: str = "h264",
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
        cp = c.get("cached_probe")
        if isinstance(cp, MediaProbe) and Path(cp.path) == Path(c["path"]):
            probes.append(cp)
        else:
            probes.append(probe_media(Path(c["path"]), is_image_hint=bool(c.get("is_image"))))

    has_clip_fx = any(
        (not is_neutral_color(c.get("color"))) or bool(c.get("timed_blurs"))
        for c in clips
    )
    # v1.2.0 Smart Render Cache: sub-second concat if all clips have valid pre-rendered segments
    pre_ver = None if (
        str(codec or "h264").lower() != "h264"
        or str(fps or "original").lower() not in ("", "original", "auto", "source")
        or has_clip_fx
    ) else _try_prerender_concat(
        clips=clips,
        audio_clips=audio_clips,
        overlays=overlays,
        bgm_ducking=bgm_ducking,
        original_volume=original_volume,
        work_dir=work_dir,
        out_path=out_path,
        on_progress=on_progress,
        should_cancel=should_cancel,
        on_process=on_process,
    )
    if pre_ver is not None:
        return pre_ver

    # v1.2.0 Fast-Cut path: lossless stream-copy for pure cut/trim/split/middle-cut with automatic fallback
    if _can_fast_cut(clips, probes, audio_clips, aspect_ratio, bgm_ducking, original_volume, overlays=overlays, resolution=resolution, fps=fps, codec=codec):
        fast_ver = _try_fast_cut_render(
            clips=clips,
            probes=probes,
            work_dir=work_dir,
            out_path=out_path,
            on_progress=on_progress,
            should_cancel=should_cancel,
            on_process=on_process,
        )
        if fast_ver is not None:
            return fast_ver

    W, H = resolve_canvas(aspect_ratio, quality, probes[0].width, probes[0].height, resolution=resolution)
    eff_fps = resolve_export_fps(fps, probes)
    fps = eff_fps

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
            speed = max(0.2, min(4.0, float(c.get("speed") or 1.0)))
            kept_segs = compute_kept_segments(in_s, out_s, c.get("cut_ranges"), strict=True)
            src_len = max(MIN_REMAINING_CLIP_SEC, sum(e - s for s, e in kept_segs))
            frames = max(1, int(round(src_len / speed * fps)))
            d = frames / fps
            c["_eff_in"] = in_s
            c["_eff_out"] = out_s
            c["_eff_speed"] = speed
            c["_kept_segs"] = kept_segs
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

    # 3b. Render/register timeline Overlay Layers (text PNGs + image overlays)
    overlay_entries: list[dict[str, Any]] = []
    for ov_i, ov in enumerate(overlays or []):
        if not isinstance(ov, dict):
            continue
        kind = str(ov.get("kind") or "text").lower()
        st_sec = max(0.0, float(ov.get("start_sec") or 0.0))
        en_sec = max(st_sec + 0.05, float(ov.get("end_sec") or (st_sec + 3.0)))
        ox = max(0.0, min(1.0, float(ov.get("x") if ov.get("x") is not None else 0.5)))
        oy = max(0.0, min(1.0, float(ov.get("y") if ov.get("y") is not None else 0.5)))
        oscale = max(0.15, min(3.5, float(ov.get("scale") if ov.get("scale") is not None else 1.0)))
        if kind == "text":
            txt = str(ov.get("text") or "").strip()
            if not txt:
                continue
            ov_png = work_dir / f"ov_txt_{ov_i}.png"
            render_text_overlay_png(
                text=txt,
                canvas_w=W,
                canvas_h=H,
                x=ox,
                y=oy,
                scale=oscale,
                out_path=ov_png,
                color=str(ov.get("color") or "#ffffff"),
                opacity=float(ov.get("opacity") if ov.get("opacity") is not None else 1.0),
            )
            inputs.extend(["-i", str(ov_png)])
            overlay_entries.append({
                "kind": "text",
                "idx": input_idx,
                "start": st_sec,
                "end": en_sec,
                "x": ox,
                "y": oy,
                "scale": oscale,
            })
            input_idx += 1
        elif kind == "image" and ov.get("path"):
            ov_path = Path(str(ov["path"]))
            if not ov_path.is_file():
                continue
            inputs.extend(["-i", str(ov_path)])
            overlay_entries.append({
                "kind": "image",
                "idx": input_idx,
                "start": st_sec,
                "end": en_sec,
                "x": ox,
                "y": oy,
                "scale": oscale,
                "opacity": max(0.05, min(1.0, float(ov.get("opacity") if ov.get("opacity") is not None else 1.0))),
            })
            input_idx += 1

    if on_progress:
        on_progress(15)

    # 4. Per-clip video + audio normalization chains
    for i, (c, p, in_idx, d, frames) in enumerate(zip(clips, probes, clip_input_indices, durs, frames_list)):
        if p.is_image:
            xf_lines, xf_lbl = _transform_filter(f"[{in_idx}:v]", i, c)
            graph.extend(xf_lines)
            fit_lines, fit_lbl = _fit_filter(xf_lbl, i, W, H, fill_mode)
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
            kept_segs = c["_kept_segs"]
            speed = c["_eff_speed"]
            if len(kept_segs) == 1:
                s0, e0 = kept_segs[0]
                graph.append(
                    f"[{in_idx}:v]trim=start={s0:.6f}:end={e0:.6f},setpts=(PTS-STARTPTS)/{speed:.6f}[vtrim_{i}]"
                )
            else:
                k = len(kept_segs)
                split_lbls = "".join(f"[vs_{i}_{m}]" for m in range(k))
                graph.append(f"[{in_idx}:v]split={k}{split_lbls}")
                seg_lbls: list[str] = []
                for m, (sm, em) in enumerate(kept_segs):
                    graph.append(
                        f"[vs_{i}_{m}]trim=start={sm:.6f}:end={em:.6f},setpts=(PTS-STARTPTS)/{speed:.6f}[vseg_{i}_{m}]"
                    )
                    seg_lbls.append(f"[vseg_{i}_{m}]")
                graph.append(
                    f"{''.join(seg_lbls)}concat=n={k}:v=1:a=0,setpts=PTS-STARTPTS[vtrim_{i}]"
                )
            xf_lines, xf_lbl = _transform_filter(f"[vtrim_{i}]", i, c)
            graph.extend(xf_lines)
            fit_lines, fit_lbl = _fit_filter(xf_lbl, i, W, H, fill_mode)
            graph.extend(fit_lines)
            graph.append(
                f"{fit_lbl}fps={fps},format=yuv420p,"
                f"tpad=stop_mode=clone:stop_duration=1,trim=end_frame={frames},setpts=PTS-STARTPTS,settb=AVTB[vbase_{i}]"
            )

        cur_clip_lbl = f"[vbase_{i}]"
        color_filters = build_ffmpeg_color_filters(c.get("color"))
        if color_filters:
            graph.append(f"{cur_clip_lbl}{','.join(color_filters)},format=yuv420p[vcol_{i}]")
            cur_clip_lbl = f"[vcol_{i}]"
        tb_lines, tb_lbl = build_ffmpeg_timed_blur_chain(cur_clip_lbl, f"c{i}", c.get("timed_blurs"), W, H)
        if tb_lines:
            graph.extend(tb_lines)
            cur_clip_lbl = tb_lbl

        if i in sub_input_indices:
            sidx = sub_input_indices[i]
            graph.append(
                f"{cur_clip_lbl}[{sidx}:v]overlay=0:0:format=auto:eof_action=repeat,fps={fps},format=yuv420p,settb=AVTB[v{i}]"
            )
        else:
            graph.append(f"{cur_clip_lbl}fps={fps},format=yuv420p,settb=AVTB[v{i}]")

        # Audio stream matching exact clip duration
        vol = 0.0 if c.get("muted") else max(0.0, min(2.0, float(c.get("volume", 1.0))))
        if p.has_audio and not p.is_image:
            kept_segs = c["_kept_segs"]
            speed = c["_eff_speed"]
            if len(kept_segs) == 1:
                s0, e0 = kept_segs[0]
                graph.append(
                    f"[{in_idx}:a]atrim=start={s0:.6f}:end={e0:.6f},asetpts=PTS-STARTPTS,"
                    f"{_atempo_chain(speed)},aresample={STUDIO_AR},"
                    f"aformat=sample_fmts=fltp:channel_layouts=stereo,"
                    f"volume={vol:.4f},apad,atrim=duration={d:.6f},asetpts=PTS-STARTPTS[a{i}]"
                )
            else:
                k = len(kept_segs)
                asplit_lbls = "".join(f"[as_{i}_{m}]" for m in range(k))
                graph.append(f"[{in_idx}:a]asplit={k}{asplit_lbls}")
                aseg_lbls: list[str] = []
                for m, (sm, em) in enumerate(kept_segs):
                    graph.append(
                        f"[as_{i}_{m}]atrim=start={sm:.6f}:end={em:.6f},asetpts=PTS-STARTPTS[aseg_{i}_{m}]"
                    )
                    aseg_lbls.append(f"[aseg_{i}_{m}]")
                graph.append(
                    f"{''.join(aseg_lbls)}concat=n={k}:v=0:a=1,asetpts=PTS-STARTPTS,"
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

    # 5b. Composite timeline Overlay Layers (text & image) over the joined video stream
    for ov_k, oe in enumerate(overlay_entries):
        oi = oe["idx"]
        st_s = max(0.0, min(total_dur, float(oe["start"])))
        en_s = max(st_s + 0.05, min(total_dur + 0.05, float(oe["end"])))
        nv = f"[vov_{ov_k}]"
        if oe["kind"] == "text":
            graph.append(
                f"{cur_v}[{oi}:v]overlay=0:0:format=auto:eof_action=repeat:"
                f"enable='between(t,{st_s:.3f},{en_s:.3f})',fps={fps},format=yuv420p,settb=AVTB{nv}"
            )
        else:
            # Image overlay scaled to percentage of canvas width, centered at (x*W, y*H)
            target_w = _even(max(32, min(W, int(round(W * 0.28 * float(oe["scale"]))))))
            ox_px = int(round(float(oe["x"]) * W))
            oy_px = int(round(float(oe["y"]) * H))
            img_op = max(0.05, min(1.0, float(oe.get("opacity", 1.0))))
            op_filter = f",colorchannelmixer=aa={img_op:.3f}" if img_op < 0.999 else ""
            graph.append(f"[{oi}:v]scale={target_w}:-2:force_original_aspect_ratio=decrease,format=rgba{op_filter}[ovimg_{ov_k}]")
            graph.append(
                f"{cur_v}[ovimg_{ov_k}]overlay=x='{ox_px}-w/2':y='{oy_px}-h/2':format=auto:eof_action=repeat:"
                f"enable='between(t,{st_s:.3f},{en_s:.3f})',fps={fps},format=yuv420p,settb=AVTB{nv}"
            )
        cur_v = nv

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
            b_kept = compute_kept_segments(b_in, b_out, b.get("cut_ranges"), strict=True)
            seg = max(MIN_REMAINING_CLIP_SEC, sum(e - s for s, e in b_kept))
            bgm_durs.append(seg)
            b_vol = 0.0 if b.get("muted") else max(0.0, min(2.0, float(b.get("volume", 1.0)))) * bgm_master_vol
            fi = max(0.0, min(float(b.get("fade_in") or 0.0), seg / 2.0))
            fo = max(0.0, min(float(b.get("fade_out") or 0.0), seg / 2.0))
            if len(b_kept) == 1:
                bs0, be0 = b_kept[0]
                b_src_lbl = f"[{bidx}:a]atrim=start={bs0:.6f}:end={be0:.6f},asetpts=PTS-STARTPTS,"
            else:
                bk = len(b_kept)
                bsplit = "".join(f"[bs_{j}_{m}]" for m in range(bk))
                graph.append(f"[{bidx}:a]asplit={bk}{bsplit}")
                bseg_lbls: list[str] = []
                for m, (bsm, bem) in enumerate(b_kept):
                    graph.append(f"[bs_{j}_{m}]atrim=start={bsm:.6f}:end={bem:.6f},asetpts=PTS-STARTPTS[bseg_{j}_{m}]")
                    bseg_lbls.append(f"[bseg_{j}_{m}]")
                graph.append(f"{''.join(bseg_lbls)}concat=n={bk}:v=0:a=1,asetpts=PTS-STARTPTS[bcat_{j}]")
                b_src_lbl = f"[bcat_{j}]"
            chain = (
                f"{b_src_lbl}"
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

    # 7. Run FFmpeg with H.264 or HEVC (NVENC if available, else CPU libx264/libx265 fallback)
    want_hevc = str(codec or "h264").lower() == "hevc"
    q_mode = str(quality or "standard").lower()
    if want_hevc:
        use_hevc_nvenc = detect_hevc_nvenc_available()
        encoders_to_try = ["hevc_nvenc", "libx265"] if use_hevc_nvenc else ["libx265"]
    else:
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
            cq = {"high": "19", "standard": "22", "compact": "28"}.get(q_mode, "22")
            cmd.extend(["-preset", "p4", "-cq", cq])
        elif enc == "libx264":
            crf = {"high": "18", "standard": "20", "compact": "26"}.get(q_mode, "20")
            cmd.extend(["-preset", "veryfast", "-crf", crf, "-threads", str(max(1, threads))])
        elif enc == "hevc_nvenc":
            cq = {"high": "23", "standard": "26", "compact": "31"}.get(q_mode, "26")
            cmd.extend(["-preset", "p4", "-cq", cq, "-tag:v", "hvc1"])
        else:  # libx265
            crf = {"high": "22", "standard": "25", "compact": "30"}.get(q_mode, "25")
            cmd.extend(["-preset", "veryfast", "-crf", crf, "-tag:v", "hvc1", "-x265-params", "log-level=error"])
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

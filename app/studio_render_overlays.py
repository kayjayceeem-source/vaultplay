"""Studio render process management, Korean-safe PIL subtitle/text overlays, media probing, and audio cutouts."""

from __future__ import annotations
from .ffmpeg_bin import ffmpeg_bin, ffprobe_bin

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
            ffprobe_bin(),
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
        ffmpeg_bin(), "-hide_banner", "-v", "error", "-y",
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



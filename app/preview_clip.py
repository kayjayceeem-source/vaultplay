"""Summary-style moving thumbnails (v0.2.3): segment plan, scale, and ffmpeg commands.

Kaycee (t3586u): a hover preview is a short "highlight summary" whose segment
count adapts to the video duration (percentages of the duration):
- duration < 10s: one continuous clip from 0s (no cuts)
- 10s <= duration < 30s: two 2.5s segments at 15%, 65%
- 30s <= duration < 180s: four 2.5s segments at 10%, 35%, 60%, 82%
- duration >= 180s: five 2.5s segments at 8%, 28%, 50%, 70%, 88%
Each segment start is clamped so start + 2.5 <= duration - 0.1.

Resolution is short-edge based so 9:16 and 16:9 keep their aspect ratio, and
nothing is ever upscaled:
- sm: short edge 360
- hd: short edge 480
"""

from __future__ import annotations
from .ffmpeg_bin import ffmpeg_bin, nvenc_gpu_args

from pathlib import Path

from .ffmpeg_bin import av1_input_decoder_args

SHORT_EDGE = {"sm": 360, "hd": 480}  # short-edge targets locked by Kaycee (t3594u)
SEGMENT_SEC = 2.5
END_MARGIN_SEC = 0.1
PREVIEW_FPS = 24

# (minimum duration inclusive, segment start fractions), longest first.
_SEGMENT_RULES: tuple[tuple[float, tuple[float, ...]], ...] = (
    (180.0, (0.08, 0.28, 0.50, 0.70, 0.88)),
    (30.0, (0.10, 0.35, 0.60, 0.82)),
    (10.0, (0.15, 0.65)),
)


def compute_preview_segments(duration_sec: float) -> list[tuple[float, float]]:
    """Pure helper: [(start_sec, length_sec), ...] for a summary preview."""
    duration = max(0.0, float(duration_sec or 0.0))
    if duration <= 0:
        return [(0.0, SEGMENT_SEC)]
    for min_duration, fractions in _SEGMENT_RULES:
        if duration >= min_duration:
            latest_start = max(0.0, duration - END_MARGIN_SEC - SEGMENT_SEC)
            return [(round(min(f * duration, latest_start), 3), SEGMENT_SEC) for f in fractions]
    return [(0.0, round(duration, 3))]


def short_edge_scale(quality: str) -> str:
    """ffmpeg scale filter limiting the short edge, never upscaling, even sizes."""
    target = SHORT_EDGE[quality]
    return (
        f"scale='if(gte(iw,ih),-2,min({target},iw))':"
        f"'if(gte(iw,ih),min({target},ih),-2)'"
    )


def build_summary_preview_command(
    source: str,
    out_mp4: Path,
    duration_sec: float,
    *,
    quality: str,
    codec: str = "",
    threads: int = 2,
    encoder: str = "libx264",
) -> list[str]:
    """Build the ffmpeg command for a muted, faststart summary preview."""
    segments = compute_preview_segments(duration_sec)
    dec_args = av1_input_decoder_args(codec)
    cmd = [ffmpeg_bin(), "-y", "-v", "error", "-threads", str(max(1, threads))]
    for start, length in segments:
        # Fast input seeking: -ss before each -i jumps straight to the segment.
        cmd += ["-ss", f"{start:.3f}", "-t", f"{length:.3f}", *dec_args, "-i", source]

    chain = f"{short_edge_scale(quality)},fps={PREVIEW_FPS},setsar=1,format=yuv420p"
    if len(segments) == 1:
        cmd += ["-vf", chain, "-map", "0:v:0"]
    else:
        parts = [f"[{i}:v:0]{chain}[v{i}]" for i in range(len(segments))]
        joined = "".join(f"[v{i}]" for i in range(len(segments)))
        graph = ";".join(parts) + f";{joined}concat=n={len(segments)}:v=1:a=0[v]"
        cmd += ["-filter_complex", graph, "-map", "[v]"]

    cmd += ["-an"]
    if encoder == "h264_nvenc":
        cmd += ["-c:v", "h264_nvenc", *nvenc_gpu_args(), "-preset", "p4", "-cq", "26"]
    else:
        crf = "28" if quality == "sm" else "26"
        cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", crf]
    cmd += ["-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out_mp4)]
    return cmd


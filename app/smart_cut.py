"""LosslessCut-style smart cut for frame-accurate trim exports.

Only the partial GOPs at the trim boundaries are re-encoded. Complete GOPs in
the middle are stream-copied. Audio is stream-copied once for the requested
range and muxed afterwards, which avoids duplicated AAC frames at joins.

The MPEG-TS concat protocol is used instead of the concat demuxer: on B-frame
H.264 the demuxer left a timestamp hole at the first join (measured on accel-agi).
"""

from __future__ import annotations
from .ffmpeg_bin import ffmpeg_bin, ffprobe_bin, nvenc_gpu_args

import os
import subprocess
from pathlib import Path

from .color_blur import is_neutral_color
from .editor_ffmpeg import (
    QUALITY_CRF,
    EditParams,
    absolute_video_maxrate_bps as _absolute_video_maxrate_bps,
    fallback_video_maxrate_bps as _fallback_video_maxrate_bps,
    probe_stream_bitrates,
)

_KEYFRAME_EPS = 0.02


def source_rotation(src: Path) -> int:
    """Display rotation (degrees) of the first video stream, 0 when unknown."""
    import json

    proc = subprocess.run(
        [
            ffprobe_bin(), "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream_side_data=rotation:stream_tags=rotate",
            "-of", "json", str(src),
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30,
    )
    if proc.returncode != 0:
        return 0
    try:
        stream = (json.loads(proc.stdout or "{}").get("streams") or [{}])[0]
    except (ValueError, IndexError):
        return 0
    for sd in stream.get("side_data_list") or []:
        if isinstance(sd, dict) and "rotation" in sd:
            try:
                return int(round(float(sd["rotation"])))
            except (TypeError, ValueError):
                pass
    tags = stream.get("tags") or {}
    try:
        return int(round(float(tags.get("rotate", 0))))
    except (TypeError, ValueError):
        return 0


def restrict_piece_permissions(work: Path) -> None:
    """Plaintext smart cut/render pieces are readable by the owner only (0600)."""
    try:
        for piece in work.iterdir():
            if piece.is_file():
                os.chmod(piece, 0o600)
    except OSError:
        pass


def smart_cut_eligible(params: EditParams, src_codec: str) -> bool:
    """Accurate trim-only H.264 exports can keep the middle of the file untouched."""
    if params.segments:
        return False
    if params.trim_start is None or params.trim_end is None:
        return False
    if params.trim_mode != "accurate":
        return False
    if (src_codec or "").lower() not in ("h264", "avc", "avc1"):
        return False
    if params.rotate or params.flip_h or params.flip_v or params.crop is not None:
        return False
    if params.timed_blurs:
        return False
    if params.color is not None and not is_neutral_color(params.color):
        return False
    if params.quality != "original":
        return False
    return params.trim_end > params.trim_start


def _run(cmd: list[str], timeout: int) -> None:
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or "ffmpeg failed")[-400:])


def _keyframes(src: Path) -> list[tuple[float, float]]:
    proc = subprocess.run(
        [
            ffprobe_bin(), "-v", "error", "-select_streams", "v:0",
            "-show_entries", "packet=pts_time,dts_time,flags",
            "-of", "csv=p=0", str(src),
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or "ffprobe failed")[-300:])
    keys: list[tuple[float, float]] = []
    for line in proc.stdout.splitlines():
        parts = line.strip().split(",")
        if len(parts) < 3 or "K" not in parts[2]:
            continue
        try:
            pts = float(parts[0])
            dts = float(parts[1])
        except ValueError:
            continue
        keys.append((pts, dts))
    keys.sort()
    return keys


def _bitrate_cap(src: Path) -> tuple[int, int]:
    info = probe_stream_bitrates(src)
    base = info["video_bps"]
    if base <= 0:
        base = _fallback_video_maxrate_bps(info["width"] or 1920, info["height"] or 1080)
    maxrate = max(400_000, int(round(base * 1.10)))
    maxrate = min(maxrate, _absolute_video_maxrate_bps(info["width"] or 1920, info["height"] or 1080))
    bufsize = max(200_000, maxrate // 2)
    return maxrate, bufsize


def _encode_boundary(
    src: Path,
    dest: Path,
    start: float,
    end: float,
    crf: int,
    maxrate: int,
    bufsize: int,
    threads: int,
    timeout: int,
) -> None:
    from .editor_ffmpeg import detect_nvenc_available

    if detect_nvenc_available():
        nv_cmd = [
            ffmpeg_bin(), "-nostdin", "-y", "-loglevel", "error",
            "-ss", f"{start:.6f}", "-to", f"{end:.6f}", "-i", str(src),
            "-map", "0:v:0", "-an",
            "-c:v", "h264_nvenc", *nvenc_gpu_args(),
            "-preset", "p4", "-rc", "vbr", "-cq", str(crf + 1), "-b:v", "0",
            "-maxrate", str(maxrate), "-bufsize", str(bufsize),
            "-pix_fmt", "yuv420p",
            "-force_key_frames", "expr:eq(n,0)",
            "-f", "mpegts", str(dest),
        ]
        nv_proc = subprocess.run(nv_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
        if nv_proc.returncode == 0 and dest.is_file() and dest.stat().st_size > 0:
            return
        dest.unlink(missing_ok=True)
    _run(
        [
            ffmpeg_bin(), "-nostdin", "-y", "-loglevel", "error",
            "-ss", f"{start:.6f}", "-to", f"{end:.6f}", "-i", str(src),
            "-map", "0:v:0", "-an",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
            "-maxrate", str(maxrate), "-bufsize", str(bufsize),
            "-pix_fmt", "yuv420p", "-threads", str(max(1, threads)),
            "-force_key_frames", "expr:eq(n,0)",
            "-f", "mpegts", str(dest),
        ],
        timeout,
    )


def try_smart_cut(
    src: Path,
    dest: Path,
    params: EditParams,
    *,
    ffmpeg_threads: int,
    timeout: int,
) -> bool:
    """Write a frame-accurate trim to dest. Return False when the caller should re-encode."""
    if not smart_cut_eligible(params, "h264"):
        return False
    # Review M1: a rotated source (phone portrait video) would mix auto-rotated
    # re-encoded boundaries with the unrotated stream-copied middle. Full render
    # handles rotation correctly.
    if source_rotation(src) % 360 != 0:
        return False
    start = float(params.trim_start)
    end = float(params.trim_end)
    work = dest.parent / "smartcut"
    work.mkdir(parents=True, exist_ok=True)
    try:
        return _try_smart_cut_in(work, src, dest, params, ffmpeg_threads=ffmpeg_threads, timeout=timeout)
    finally:
        restrict_piece_permissions(work)


def _try_smart_cut_in(
    work: Path,
    src: Path,
    dest: Path,
    params: EditParams,
    *,
    ffmpeg_threads: int,
    timeout: int,
) -> bool:
    start = float(params.trim_start)
    end = float(params.trim_end)
    try:
        keys = _keyframes(src)
        if len(keys) < 2:
            return False
        start_on_key = any(abs(pts - start) <= _KEYFRAME_EPS for pts, _dts in keys)
        next_after_start = next((pts for pts, _dts in keys if pts > start + _KEYFRAME_EPS), None)
        before_end = [item for item in keys if item[0] < end - _KEYFRAME_EPS]
        if next_after_start is None or not before_end:
            return False
        last_before_end_pts, last_before_end_dts = before_end[-1]
        middle_start = start if start_on_key else next_after_start
        # Stop the copied middle before the keyframe that begins the tail.
        # The keyframe DTS is earlier than its PTS when B-frames are present;
        # cutting on PTS kept that keyframe and duplicated it (measured).
        middle_end = last_before_end_dts
        if middle_end <= middle_start + _KEYFRAME_EPS:
            return False

        bufsize, crf, maxrate, parts = __try_smart_cut_in_step(ffmpeg_threads, middle_end, middle_start, next_after_start, params, src, start, start_on_key, timeout, work)
        end_on_key = any(abs(pts - end) <= _KEYFRAME_EPS for pts, _dts in keys)
        if not end_on_key:
            tail = work / "tail.ts"
            _encode_boundary(src, tail, last_before_end_pts, end, crf, maxrate, bufsize, ffmpeg_threads, timeout)
            parts.append(tail)
        if not parts:
            return False

        video = work / "video.mp4"
        concat_arg = "concat:" + "|".join(str(p) for p in parts)
        _run(
            [ffmpeg_bin(), "-nostdin", "-y", "-loglevel", "error", "-i", concat_arg, "-c", "copy", "-an", str(video)],
            timeout,
        )

        if params.mute:
            video.replace(dest)
            return dest.is_file() and dest.stat().st_size > 0

        audio = work / "audio.m4a"
        audio_cmd = [
            ffmpeg_bin(), "-nostdin", "-y", "-loglevel", "error",
            "-ss", f"{start:.6f}", "-to", f"{end:.6f}", "-i", str(src),
            "-vn", "-c:a", "copy", str(audio),
        ]
        audio_proc = subprocess.run(audio_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
        if audio_proc.returncode != 0 or not audio.is_file() or audio.stat().st_size == 0:
            video.replace(dest)
            return dest.is_file() and dest.stat().st_size > 0
        _run(
            [
                ffmpeg_bin(), "-nostdin", "-y", "-loglevel", "error",
                "-i", str(video), "-i", str(audio),
                "-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
                "-movflags", "+faststart", str(dest),
            ],
            timeout,
        )
        return dest.is_file() and dest.stat().st_size > 0
    except (RuntimeError, OSError, subprocess.TimeoutExpired, StopIteration):
        dest.unlink(missing_ok=True)
        return False


# Public aliases for cross-module use
KEYFRAME_EPS = _KEYFRAME_EPS
bitrate_cap = _bitrate_cap
keyframes = _keyframes


def __try_smart_cut_in_step(ffmpeg_threads, middle_end, middle_start, next_after_start, params, src, start, start_on_key, timeout, work):
    parts: list[Path] = []
    crf = QUALITY_CRF.get(params.quality, 20)
    maxrate, bufsize = _bitrate_cap(src)
    if not start_on_key:
        head = work / "head.ts"
        _encode_boundary(src, head, start, next_after_start, crf, maxrate, bufsize, ffmpeg_threads, timeout)
        parts.append(head)
    mid = work / "mid.ts"
    _run(
        [
            ffmpeg_bin(), "-nostdin", "-y", "-loglevel", "error",
            "-ss", f"{middle_start:.6f}", "-to", f"{middle_end:.6f}", "-i", str(src),
            "-map", "0:v:0", "-an", "-c:v", "copy", "-f", "mpegts", str(mid),
        ],
        timeout,
    )
    parts.append(mid)
    return bufsize, crf, maxrate, parts


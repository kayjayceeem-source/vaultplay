"""Studio Smart Rendering (Premiere Pro Smart Rendering / DaVinci Resolve
'Bypass re-encode when possible' / LosslessCut smart cut).

For Studio timelines exported as H.264 whose source clips already match the
output canvas and codec:
- Untouched spans of a clip stream-copy complete middle GOPs (-c:v copy) and
  re-encode only the partial boundary GOPs at non-keyframe cut points.
- Time-bounded effect spans (e.g. timed_blurs) re-encode only the affected
  sub-span, leaving surrounding clean spans stream-copied.
- Re-encoded pieces use NVENC (least-contested GPU via nvenc_gpu_args()) when
  available with automatic libx264 fallback, preserving the bitrate cap rule.
- Pieces are concatenated via MPEG-TS (B-frame timestamp-safe) and muxed with
  stream-copied or cleanly joined audio.
- Any unsupported feature or verification mismatch returns None so
  render_studio_project falls back seamlessly to the full render path.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Callable, Optional

from .color_blur import build_ffmpeg_color_filters, build_ffmpeg_timed_blur_chain, is_neutral_color
from .editor import detect_nvenc_available
from .editor_ffmpeg import QUALITY_CRF
from .ffmpeg_bin import ffmpeg_bin, nvenc_gpu_args
from .smart_cut import KEYFRAME_EPS as _KEYFRAME_EPS, bitrate_cap as _bitrate_cap, keyframes as _keyframes
from .studio_render_filters import (
    ExportVerification,
    MediaProbe,
    StudioRenderCanceled,
    _has_clip_transform,
    resolve_canvas,
    run_cancellable,
    verify_export_ffprobe,
)
from .studio_render_overlays import compute_kept_segments


def _merge_intervals(intervals: list[tuple[float, float]], lo: float, hi: float) -> list[tuple[float, float]]:
    """Clamp intervals to [lo, hi] and merge overlapping/touching ones."""
    clamped: list[tuple[float, float]] = []
    for a, b in intervals:
        s = max(lo, float(a))
        e = min(hi, float(b))
        if e > s + 0.02:
            clamped.append((s, e))
    if not clamped:
        return []
    clamped.sort()
    merged = [clamped[0]]
    for s, e in clamped[1:]:
        ps, pe = merged[-1]
        if s <= pe + 0.02:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return merged


def _split_clean_and_fx(
    seg_s: float,
    seg_e: float,
    fx_intervals: list[tuple[float, float]],
) -> list[tuple[str, float, float]]:
    """Split [seg_s, seg_e] into alternating ('clean', a, b) and ('fx', a, b) spans."""
    merged = _merge_intervals(fx_intervals, seg_s, seg_e)
    if not merged:
        return [("clean", seg_s, seg_e)]
    out: list[tuple[str, float, float]] = []
    cur = seg_s
    for a, b in merged:
        if a > cur + 0.02:
            out.append(("clean", cur, a))
        out.append(("fx", a, b))
        cur = b
    if seg_e > cur + 0.02:
        out.append(("clean", cur, seg_e))
    return out


def _encode_ts_span(
    src: Path,
    dest: Path,
    start: float,
    end: float,
    *,
    vf: str | None = None,
    filter_complex: tuple[str, str] | None = None,
    crf: int,
    maxrate: int,
    bufsize: int,
    threads: int,
    use_nvenc: bool,
    timeout: int,
    should_cancel: Optional[Callable[[], bool]] = None,
    on_process: Optional[Callable[[Optional["subprocess.Popen[str]"]], None]] = None,
) -> bool:
    """Encode [start, end] of src to an H.264 MPEG-TS piece (NVENC with libx264 fallback)."""
    encoders = ["h264_nvenc", "libx264"] if use_nvenc else ["libx264"]
    for enc in encoders:
        cmd: list[str] = [
            ffmpeg_bin(), "-nostdin", "-y", "-loglevel", "error",
            "-ss", f"{start:.6f}", "-to", f"{end:.6f}",
            "-i", str(src),
            "-an",
        ]
        if filter_complex is not None:
            fc_str, out_lbl = filter_complex
            cmd.extend(["-filter_complex", fc_str, "-map", out_lbl])
        else:
            cmd.extend(["-map", "0:v:0"])
            if vf:
                cmd.extend(["-vf", vf])
        if enc == "h264_nvenc":
            cmd.extend([
                "-c:v", "h264_nvenc", *nvenc_gpu_args(),
                "-preset", "p4", "-rc", "vbr", "-cq", str(crf + 1), "-b:v", "0",
                "-maxrate", str(maxrate), "-bufsize", str(bufsize),
            ])
        else:
            cmd.extend([
                "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
                "-maxrate", str(maxrate), "-bufsize", str(bufsize),
                "-threads", str(max(1, threads)),
            ])
        cmd.extend([
            "-pix_fmt", "yuv420p",
            "-force_key_frames", "expr:eq(n,0)",
            "-f", "mpegts", str(dest),
        ])
        proc = run_cancellable(cmd, timeout=timeout, should_cancel=should_cancel, on_process=on_process)
        if proc.returncode == 0 and dest.is_file() and dest.stat().st_size > 0:
            return True
        dest.unlink(missing_ok=True)
    return False


def _shift_timed_blurs(blurs: list[dict[str, Any]], span_start: float, span_end: float) -> list[dict[str, Any]]:
    """Shift timed_blurs to be relative to span_start for a re-encoded sub-span."""
    shifted: list[dict[str, Any]] = []
    for b in blurs:
        try:
            bs = float(b.get("start_sec", 0.0))
            be = float(b.get("end_sec", 0.0))
        except (TypeError, ValueError):
            continue
        if be <= span_start or bs >= span_end:
            continue
        nb = dict(b)
        nb["start_sec"] = max(0.0, bs - span_start)
        nb["end_sec"] = max(0.01, min(span_end, be) - span_start)
        shifted.append(nb)
    return shifted


def _can_copy_middle(keys: list[tuple[float, float]], start: float, end: float) -> tuple[bool, bool, bool, float, float, float, float]:
    """Return (copyable, start_on_key, end_on_key, next_after_start, middle_start, middle_end, last_before_end_pts)."""
    if len(keys) < 2:
        return (False, False, False, 0.0, 0.0, 0.0, 0.0)
    start_on_key = any(abs(pts - start) <= _KEYFRAME_EPS for pts, _dts in keys)
    next_after_start = next((pts for pts, _dts in keys if pts > start + _KEYFRAME_EPS), None)
    before_end = [item for item in keys if item[0] < end - _KEYFRAME_EPS]
    if next_after_start is None or not before_end:
        return (False, False, False, 0.0, 0.0, 0.0, 0.0)
    last_before_end_pts, last_before_end_dts = before_end[-1]
    middle_start = start if start_on_key else next_after_start
    middle_end = last_before_end_dts
    if middle_end <= middle_start + _KEYFRAME_EPS:
        return (False, False, False, 0.0, 0.0, 0.0, 0.0)
    end_on_key = any(abs(pts - end) <= _KEYFRAME_EPS for pts, _dts in keys)
    return (True, start_on_key, end_on_key, next_after_start, middle_start, middle_end, last_before_end_pts)


def try_studio_smart_render(
    *,
    clips: list[dict[str, Any]],
    probes: list[MediaProbe],
    audio_clips: list[dict[str, Any]],
    overlays: list[dict[str, Any]] | None,
    aspect_ratio: str,
    bgm_ducking: bool,
    original_volume: float,
    quality: str,
    resolution: str,
    fps: str | int,
    codec: str,
    work_dir: Path,
    out_path: Path,
    threads: int = 2,
    on_progress: Optional[Callable[[int], None]] = None,
    should_cancel: Optional[Callable[[], bool]] = None,
    on_process: Optional[Callable[[Optional["subprocess.Popen[str]"]], None]] = None,
) -> Optional[ExportVerification]:
    """Attempt Premiere/Resolve/LosslessCut-style smart rendering; return None to fall back."""
    from .smart_cut import restrict_piece_permissions

    try:
        return _try_studio_smart_render(
            clips=clips, probes=probes, audio_clips=audio_clips, overlays=overlays,
            aspect_ratio=aspect_ratio, bgm_ducking=bgm_ducking, original_volume=original_volume,
            quality=quality, resolution=resolution, fps=fps, codec=codec, work_dir=work_dir,
            out_path=out_path, threads=threads, on_progress=on_progress,
            should_cancel=should_cancel, on_process=on_process,
        )
    finally:
        restrict_piece_permissions(work_dir / "smartrender")


def _try_studio_smart_render(
    *,
    clips: list[dict[str, Any]],
    probes: list[MediaProbe],
    audio_clips: list[dict[str, Any]],
    overlays: list[dict[str, Any]] | None,
    aspect_ratio: str,
    bgm_ducking: bool,
    original_volume: float,
    quality: str,
    resolution: str,
    fps: str | int,
    codec: str,
    work_dir: Path,
    out_path: Path,
    threads: int = 2,
    on_progress: Optional[Callable[[int], None]] = None,
    should_cancel: Optional[Callable[[], bool]] = None,
    on_process: Optional[Callable[[Optional["subprocess.Popen[str]"]], None]] = None,
) -> Optional[ExportVerification]:
    if not clips or str(codec or "h264").lower() != "h264":
        return None
    if audio_clips or bgm_ducking or abs(float(original_volume) - 1.0) > 0.01:
        return None
    if overlays:
        # Overlays use complex PNG/drawtext compositing; let full render handle them for 100% parity.
        return None
    if str(fps or "original").lower() not in ("", "original", "auto", "source"):
        return None

    first = probes[0]
    if first.is_image or not first.has_video or first.width <= 0 or first.height <= 0:
        return None
    res_norm = str(resolution or "").strip().lower()
    if res_norm in ("", "original", "auto", "source") and aspect_ratio in ("source", "original"):
        W, H = first.width, first.height
    else:
        W, H = resolve_canvas(aspect_ratio, quality, first.width, first.height, resolution=resolution)

    # Build per-clip span plan; bail out cleanly if any clip uses features better handled by full render.
    plan: list[dict[str, Any]] = []
    audio_segs: list[tuple[Path, float, float, bool, str]] = []
    key_cache: dict[Path, list[tuple[float, float]]] = {}
    any_stream_copy = False
    expected_dur = 0.0

    from .smart_cut import source_rotation

    rotation_cache: dict[Path, int] = {}
    for c, p in zip(clips, probes):
        if p.is_image or not p.has_video:
            return None
        # Review M1: rotated sources mix auto-rotated re-encoded spans with the
        # unrotated stream-copied middle. Fall back to the full render.
        if p.path not in rotation_cache:
            rotation_cache[p.path] = source_rotation(p.path)
        if rotation_cache[p.path] % 360 != 0:
            return None
        if (p.video_codec or "").lower() not in ("h264", "avc", "avc1"):
            return None
        if (p.width, p.height) != (W, H):
            return None
        if p.has_audio != first.has_audio:
            return None
        if abs(float(c.get("speed") or 1.0) - 1.0) > 0.001:
            return None
        if bool(c.get("muted")) or abs(float(c.get("volume") if c.get("volume") is not None else 1.0) - 1.0) > 0.01:
            return None
        if c.get("subtitle") or _has_clip_transform(c):
            return None
        tr = str(c.get("transition") or "cut").lower()
        if tr not in ("", "cut", "none"):
            return None

        src_dur = p.duration if p.duration > 0 else max(0.2, float(c.get("out_sec") or 1.0))
        in_s = max(0.0, min(float(c.get("in_sec") or 0.0), max(0.0, src_dur - 0.1)))
        raw_out = float(c.get("out_sec") or src_dur)
        out_s = min(src_dur, max(in_s + 0.1, raw_out))
        kept = compute_kept_segments(in_s, out_s, c.get("cut_ranges") or [])
        if not kept:
            continue

        color_fx = not is_neutral_color(c.get("color"))
        blurs = list(c.get("timed_blurs") or [])
        if p.path not in key_cache:
            try:
                key_cache[p.path] = _keyframes(p.path)
            except Exception:
                return None
        keys = key_cache[p.path]

        for seg_s, seg_e in kept:
            expected_dur += max(0.0, seg_e - seg_s)
            audio_segs.append((p.path, seg_s, seg_e, p.has_audio, (p.audio_codec or "").lower()))
            if color_fx:
                plan.append({"kind": "fx", "src": p.path, "start": seg_s, "end": seg_e, "clip": c, "probe": p})
                continue
            blur_intervals = []
            for b in blurs:
                try:
                    blur_intervals.append((float(b.get("start_sec", 0.0)), float(b.get("end_sec", 0.0))))
                except (TypeError, ValueError):
                    pass
            for kind, a, b in _split_clean_and_fx(seg_s, seg_e, blur_intervals):
                if kind == "clean":
                    cm = _can_copy_middle(keys, a, b)
                    if cm[0]:
                        any_stream_copy = True
                    plan.append({"kind": "clean", "src": p.path, "start": a, "end": b, "cm": cm, "probe": p})
                else:
                    plan.append({"kind": "fx", "src": p.path, "start": a, "end": b, "clip": c, "probe": p})

    if not plan or not any_stream_copy or expected_dur <= 0.1:
        return None

    q_mode = str(quality or "standard").lower()
    crf = {"high": 20, "standard": 21, "compact": 26}.get(q_mode, QUALITY_CRF.get("original", 20))
    use_nvenc = detect_nvenc_available()

    smart_dir = work_dir / "smartrender"
    smart_dir.mkdir(parents=True, exist_ok=True)
    parts: list[Path] = []
    cap_cache: dict[Path, tuple[int, int]] = {}

    try:
        for idx, item in enumerate(plan):
            if should_cancel and should_cancel():
                raise StudioRenderCanceled("사용자가 렌더링을 취소했습니다.")
            src_p: Path = item["src"]
            if src_p not in cap_cache:
                cap_cache[src_p] = _bitrate_cap(src_p)
            maxrate, bufsize = cap_cache[src_p]
            a = float(item["start"])
            b = float(item["end"])

            if item["kind"] == "clean":
                copyable, start_on_key, end_on_key, next_after_start, middle_start, middle_end, last_before_end_pts = item["cm"]
                if not copyable:
                    piece = smart_dir / f"p{idx:03d}_full.ts"
                    if not _encode_ts_span(
                        src_p, piece, a, b, vf=None, crf=crf, maxrate=maxrate, bufsize=bufsize,
                        threads=threads, use_nvenc=use_nvenc, timeout=180,
                        should_cancel=should_cancel, on_process=on_process,
                    ):
                        return None
                    parts.append(piece)
                else:
                    if not start_on_key:
                        head = smart_dir / f"p{idx:03d}_head.ts"
                        if not _encode_ts_span(
                            src_p, head, a, next_after_start, vf=None, crf=crf, maxrate=maxrate, bufsize=bufsize,
                            threads=threads, use_nvenc=use_nvenc, timeout=120,
                            should_cancel=should_cancel, on_process=on_process,
                        ):
                            return None
                        parts.append(head)
                    mid = smart_dir / f"p{idx:03d}_mid.ts"
                    proc = run_cancellable(
                        [
                            ffmpeg_bin(), "-nostdin", "-y", "-loglevel", "error",
                            "-ss", f"{middle_start:.6f}", "-to", f"{middle_end:.6f}",
                            "-i", str(src_p),
                            "-map", "0:v:0", "-an", "-c:v", "copy", "-f", "mpegts", str(mid),
                        ],
                        timeout=120, should_cancel=should_cancel, on_process=on_process,
                    )
                    if proc.returncode != 0 or not mid.is_file() or mid.stat().st_size == 0:
                        return None
                    parts.append(mid)
                    if not end_on_key:
                        tail = smart_dir / f"p{idx:03d}_tail.ts"
                        if not _encode_ts_span(
                            src_p, tail, last_before_end_pts, b, vf=None, crf=crf, maxrate=maxrate, bufsize=bufsize,
                            threads=threads, use_nvenc=use_nvenc, timeout=120,
                            should_cancel=should_cancel, on_process=on_process,
                        ):
                            return None
                        parts.append(tail)
            else:
                # Re-encode only the effects sub-span
                c = item["clip"]
                color_filters = build_ffmpeg_color_filters(c.get("color"))
                shifted_blurs = _shift_timed_blurs(list(c.get("timed_blurs") or []), a, b)
                vf: str | None = None
                fc_pair: tuple[str, str] | None = None
                if shifted_blurs:
                    g_lines: list[str] = []
                    cur_lbl = "[0:v:0]"
                    if color_filters:
                        g_lines.append(f"{cur_lbl}{','.join(color_filters)},format=yuv420p[vcol]")
                        cur_lbl = "[vcol]"
                    tb_lines, tb_lbl = build_ffmpeg_timed_blur_chain(cur_lbl, f"sr{idx}", shifted_blurs, W, H)
                    if tb_lines:
                        g_lines.extend(tb_lines)
                        cur_lbl = tb_lbl
                    if g_lines:
                        fc_pair = (";".join(g_lines), cur_lbl)
                elif color_filters:
                    vf = ",".join(color_filters)
                piece = smart_dir / f"p{idx:03d}_fx.ts"
                if not _encode_ts_span(
                    src_p, piece, a, b, vf=vf, filter_complex=fc_pair, crf=crf, maxrate=maxrate, bufsize=bufsize,
                    threads=threads, use_nvenc=use_nvenc, timeout=300,
                    should_cancel=should_cancel, on_process=on_process,
                ):
                    return None
                parts.append(piece)

            if on_progress:
                on_progress(min(80, 10 + int(70 * (idx + 1) / len(plan))))

        if not parts:
            return None

        video_mp4 = smart_dir / "video.mp4"
        concat_arg = "concat:" + "|".join(str(p) for p in parts)
        v_proc = run_cancellable(
            [ffmpeg_bin(), "-nostdin", "-y", "-loglevel", "error", "-i", concat_arg, "-c", "copy", "-an", str(video_mp4)],
            timeout=180, should_cancel=should_cancel, on_process=on_process,
        )
        if v_proc.returncode != 0 or not video_mp4.is_file() or video_mp4.stat().st_size == 0:
            return None

        if not first.has_audio:
            mux_proc = run_cancellable(
                [ffmpeg_bin(), "-nostdin", "-y", "-loglevel", "error", "-i", str(video_mp4), "-c", "copy", "-movflags", "+faststart", str(out_path)],
                timeout=120, should_cancel=should_cancel, on_process=on_process,
            )
            if mux_proc.returncode != 0:
                out_path.unlink(missing_ok=True)
                return None
        else:
            # Merge contiguous audio segments from the same source so AAC can be stream-copied.
            merged_aud: list[tuple[Path, float, float, bool, str]] = []
            for seg in audio_segs:
                if merged_aud and merged_aud[-1][0] == seg[0] and abs(merged_aud[-1][2] - seg[1]) <= 0.02:
                    p0, s0, _e0, ha0, ac0 = merged_aud[-1]
                    merged_aud[-1] = (p0, s0, seg[2], ha0, ac0)
                else:
                    merged_aud.append(seg)
            audio_segs = merged_aud
            audio_out = smart_dir / "audio.m4a"
            if len(audio_segs) == 1 and audio_segs[0][4] == "aac":
                s_p, s0, e0, _, _ = audio_segs[0]
                a_proc = run_cancellable(
                    [ffmpeg_bin(), "-nostdin", "-y", "-loglevel", "error", "-ss", f"{s0:.6f}", "-to", f"{e0:.6f}", "-i", str(s_p), "-vn", "-c:a", "copy", str(audio_out)],
                    timeout=120, should_cancel=should_cancel, on_process=on_process,
                )
            else:
                a_cmd: list[str] = [ffmpeg_bin(), "-nostdin", "-y", "-loglevel", "error"]
                for s_p, s0, e0, _, _ in audio_segs:
                    a_cmd.extend(["-ss", f"{s0:.6f}", "-to", f"{e0:.6f}", "-i", str(s_p)])
                if len(audio_segs) == 1:
                    a_cmd.extend(["-vn", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2", str(audio_out)])
                else:
                    fc = "".join(f"[{i}:a:0]" for i in range(len(audio_segs))) + f"concat=n={len(audio_segs)}:v=0:a=1[a]"
                    a_cmd.extend(["-filter_complex", fc, "-map", "[a]", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2", str(audio_out)])
                a_proc = run_cancellable(a_cmd, timeout=180, should_cancel=should_cancel, on_process=on_process)
            if a_proc.returncode != 0 or not audio_out.is_file() or audio_out.stat().st_size == 0:
                out_path.unlink(missing_ok=True)
                return None
            mux_proc = run_cancellable(
                [
                    ffmpeg_bin(), "-nostdin", "-y", "-loglevel", "error",
                    "-i", str(video_mp4), "-i", str(audio_out),
                    "-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
                    "-movflags", "+faststart", str(out_path),
                ],
                timeout=120, should_cancel=should_cancel, on_process=on_process,
            )
            if mux_proc.returncode != 0:
                out_path.unlink(missing_ok=True)
                return None

        if on_progress:
            on_progress(95)
        ver = verify_export_ffprobe(out_path, expected_dur)
        if ver.width != W or ver.height != H or abs(ver.duration_sec - expected_dur) > max(0.35, expected_dur * 0.03):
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

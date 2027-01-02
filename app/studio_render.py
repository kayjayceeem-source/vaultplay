"""KeepPlay Studio Render Engine — orchestrates multi-clip timelines, fast-cut, and final export.

Helper modules:
  - app.studio_render_overlays: process control, PIL text/subtitle overlays, ffprobe, audio cutout
  - app.studio_render_filters: canvas/transform/fit filters, NVENC detection, verification
"""

from __future__ import annotations
from .ffmpeg_bin import ffmpeg_bin, nvenc_gpu_args

import logging
import subprocess
from pathlib import Path
from typing import Any, Callable, Optional

from .color_blur import build_ffmpeg_color_filters, build_ffmpeg_timed_blur_chain, is_neutral_color
from .studio_v19_filters import (
    build_overlay_anim_xy,
    build_overlay_fade_filter,
    build_text_overlay_animated_filters,
    build_video_overlay_filters,
    register_video_overlay_input,
    resolve_xfade_name,
)
from .hardware import detect_hardware as _detect_hw
def detect_nvenc_available() -> bool:
    return _detect_hw().has_nvenc
from .studio_render_overlays import (  # noqa: F401 - public re-exports
    ExportVerification,
    MediaProbe,
    StudioRenderCanceled,
    MAX_CUT_RANGES_PER_CLIP,
    MAX_STUDIO_FPS,
    MIN_REMAINING_CLIP_SEC,
    MIN_STUDIO_FPS,
    STUDIO_AR,
    STUDIO_FFMPEG_TIMEOUT_SEC,
    STUDIO_FPS,
    StudioRenderError,
    parse_hex_color as _parse_hex_color,
    safe_float as _safe_float,
    compute_kept_segments,
    find_korean_font,
    probe_media,
    render_audio_cutout,
    render_subtitle_png,
    render_text_overlay_png,
    run_cancellable,
    terminate_process_tree,
)
from .studio_render_filters import (  # noqa: F401 - public re-exports
    atempo_chain as _atempo_chain,
    cap_canvas as _cap_canvas,
    even as _even,
    fit_filter as _fit_filter,
    has_clip_transform as _has_clip_transform,
    is_keyframe_aligned as _is_keyframe_aligned,
    transform_filter as _transform_filter,
    try_prerender_concat as _try_prerender_concat,
    detect_hevc_nvenc_available,
    estimate_studio_export_bytes,
    MAX_STUDIO_DIM,
    MAX_STUDIO_PIXELS,
    resolve_canvas,
    resolve_export_fps,
    verify_export_ffprobe,
)

logger = logging.getLogger("vaultplay.studio_render")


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
    fill_mode: str = "blur",
    audio_cleanup: bool = False,
) -> bool:
    """True when export is a pure cut/trim/split/middle-cut eligible for stream-copy."""
    if not clips or audio_clips or overlays or bgm_ducking or audio_cleanup or fill_mode == "cover":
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
                ffmpeg_bin(), "-y", "-v", "error",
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
                    ffmpeg_bin(), "-y", "-v", "error",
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
                ffmpeg_bin(), "-y", "-v", "error",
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




def _try_fast_studio_paths(*, clips, audio_clips, overlays, probes, has_clip_fx, aspect_ratio, fill_mode, bgm_ducking, original_volume, audio_cleanup, quality, resolution, fps, codec, work_dir, out_path, threads, on_progress, should_cancel, on_process):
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
    if _can_fast_cut(clips, probes, audio_clips, aspect_ratio, bgm_ducking, original_volume, overlays=overlays, resolution=resolution, fps=fps, codec=codec, fill_mode=fill_mode, audio_cleanup=audio_cleanup):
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

    # v1.7.1 Smart Rendering (Premiere Pro / DaVinci Resolve / LosslessCut):
    # default path for frame-accurate trims/cuts and partial-effects timelines;
    # stream-copies untouched complete GOPs and re-encodes only cut boundaries / effect spans.
    from .studio_smart_render import try_studio_smart_render

    smart_ver = try_studio_smart_render(
        clips=clips,
        probes=probes,
        audio_clips=audio_clips,
        overlays=overlays,
        aspect_ratio=aspect_ratio,
        bgm_ducking=bgm_ducking,
        original_volume=original_volume,
        quality=quality,
        resolution=resolution,
        fps=fps,
        codec=codec,
        work_dir=work_dir,
        out_path=out_path,
        threads=threads,
        on_progress=on_progress,
        should_cancel=should_cancel,
        on_process=on_process,
    )
    if smart_ver is not None:
        return smart_ver

    return None


def _register_clip_audio_sub_inputs(clips, probes, audio_clips, *, W, H, fps, work_dir, inputs, input_idx):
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
    return clip_input_indices, durs, frames_list, bgm_input_indices, bgm_probes, sub_input_indices, input_idx


def _ov_anim(ov: dict[str, Any]) -> dict[str, Any]:
    return {"fade_in": float(ov.get("fade_in") or 0.0), "fade_out": float(ov.get("fade_out") or 0.0), "animation": str(ov.get("animation") or "none")}


def _register_overlay_inputs(overlays, *, W, H, work_dir, inputs, input_idx):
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
            z_idx = int(ov.get("z_index") or 0)
            inputs.extend(["-i", str(ov_png)])
            overlay_entries.append({
                "kind": "text",
                "idx": input_idx,
                "order": ov_i,
                "z_index": z_idx,
                "start": st_sec,
                "end": en_sec,
                "x": ox,
                "y": oy,
                "scale": oscale, **_ov_anim(ov),
            })
            input_idx += 1
        elif kind in ("image", "pen") and ov.get("path"):
            ov_path = Path(str(ov["path"]))
            if not ov_path.is_file():
                continue
            z_idx = int(ov.get("z_index") or 0)
            ow = float(ov["w"]) if ov.get("w") is not None else None
            oh = float(ov["h"]) if ov.get("h") is not None else None
            inputs.extend(["-i", str(ov_path)])
            overlay_entries.append({
                "kind": "image",
                "idx": input_idx,
                "order": ov_i,
                "z_index": z_idx,
                "start": st_sec,
                "end": en_sec,
                "x": ox,
                "y": oy,
                "w": max(0.02, min(1.0, ow)) if ow is not None else None,
                "h": max(0.02, min(1.0, oh)) if oh is not None else None,
                "keep_aspect": bool(ov.get("keep_aspect", True)),
                "scale": oscale,
                "opacity": max(0.05, min(1.0, float(ov.get("opacity") if ov.get("opacity") is not None else 1.0))), **_ov_anim(ov),
            })
            input_idx += 1
        elif kind == "video" and ov.get("path"):
            ve, input_idx = register_video_overlay_input(
                ov, ov_i, st_sec=st_sec, en_sec=en_sec, ox=ox, oy=oy, oscale=oscale,
                inputs=inputs, input_idx=input_idx,
            )
            if ve is not None:
                overlay_entries.append(ve)

    return overlay_entries, input_idx


def _append_clip_video_chain(i, c, p, in_idx, d, frames, *, W, H, fps, fill_mode, sub_input_indices, graph):
    if p.is_image:
        xf_lines, xf_lbl = _transform_filter(f"[{in_idx}:v]", i, c)
        graph.extend(xf_lines)
        fit_lines, fit_lbl = _fit_filter(xf_lbl, i, W, H, fill_mode, float(c.get("fill_x", 0.5)), float(c.get("fill_y", 0.5)))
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
        fit_lines, fit_lbl = _fit_filter(xf_lbl, i, W, H, fill_mode, float(c.get("fill_x", 0.5)), float(c.get("fill_y", 0.5)))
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



def _append_clip_audio_chain(i, c, p, in_idx, d, *, graph):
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


def _append_joins_and_overlays(clips, durs, overlay_entries, *, W, H, fps, graph):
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
            xfade_name = resolve_xfade_name(tr_type)
            graph.append(
                f"{cur_v}[v{k}]xfade=transition={xfade_name}:duration={tr_dur:.6f}:offset={offset:.6f},fps={fps},settb=AVTB{nv}"
            )
            graph.append(f"{cur_a}[a{k}]acrossfade=d={tr_dur:.6f}:c1=tri:c2=tri{na}")
            cur_len = offset + durs[k]
        cur_v, cur_a = nv, na

    total_dur = cur_len

    # 5b. Composite timeline Overlay Layers (text & image) in ascending z_index order
    ordered_overlays = sorted(
        overlay_entries,
        key=lambda e: (int(e.get("z_index", 0)), int(e.get("order", 0))),
    )
    for ov_k, oe in enumerate(ordered_overlays):
        oi = oe["idx"]
        st_s = max(0.0, min(total_dur, float(oe["start"])))
        en_s = max(st_s + 0.05, min(total_dur + 0.05, float(oe["end"])))
        nv = f"[vov_{ov_k}]"
        if oe["kind"] == "text":
            graph.extend(build_text_overlay_animated_filters(ov_k=ov_k, oe=oe, cur_v=cur_v, W=W, H=H, fps=fps, st_s=st_s, en_s=en_s, nv=nv))
        elif oe["kind"] == "video":
            _vf = build_overlay_fade_filter(st_s, en_s, oe.get("fade_in", 0), oe.get("fade_out", 0), oe.get("animation", "none"))
            graph.extend(build_video_overlay_filters(ov_k=ov_k, oe=oe, cur_v=cur_v, W=W, H=H, fps=fps, st_s=st_s, en_s=en_s, nv=nv, extra_pre_filter=_vf))
        else:
            img_op = max(0.05, min(1.0, float(oe.get("opacity", 1.0))))
            op_filter = f",colorchannelmixer=aa={img_op:.3f}" if img_op < 0.999 else ""
            if oe.get("w") is not None and oe.get("h") is not None:
                # Box model: center (x, y) and normalized (w, h) matching stage preview
                tw = max(2, min(W, int(round(float(oe["w"]) * W))))
                th = max(2, min(H, int(round(float(oe["h"]) * H))))
                ox_px = int(round((float(oe["x"]) - float(oe["w"]) / 2.0) * W))
                oy_px = int(round((float(oe["y"]) - float(oe["h"]) / 2.0) * H))
                ox_px = max(-tw + 2, min(W - 2, ox_px))
                oy_px = max(-th + 2, min(H - 2, oy_px))
                graph.append(f"[{oi}:v]format=rgba,scale={tw}:{th}:flags=lanczos{op_filter}[ovimg_{ov_k}]")
                graph.append(
                    f"{cur_v}[ovimg_{ov_k}]overlay=x={ox_px}:y={oy_px}:format=auto:eof_action=repeat:"
                    f"enable='between(t,{st_s:.3f},{en_s:.3f})',fps={fps},format=yuv420p,settb=AVTB{nv}"
                )
            else:
                # Legacy scale model: percentage of canvas width, centered at (x*W, y*H)
                target_w = _even(max(32, min(W, int(round(W * 0.28 * float(oe["scale"]))))))
                ox_px = int(round(float(oe["x"]) * W))
                oy_px = int(round(float(oe["y"]) * H))
                graph.append(f"[{oi}:v]format=rgba,scale={target_w}:-2:force_original_aspect_ratio=decrease{op_filter}[ovimg_{ov_k}]")
                graph.append(
                    f"{cur_v}[ovimg_{ov_k}]overlay=x='{ox_px}-w/2':y='{oy_px}-h/2':format=auto:eof_action=repeat:"
                    f"enable='between(t,{st_s:.3f},{en_s:.3f})',fps={fps},format=yuv420p,settb=AVTB{nv}"
                )
        cur_v = nv
    return cur_v, cur_a, total_dur


def _append_bgm_mix_chain(audio_clips, bgm_input_indices, bgm_probes, *, cur_a, total_dur, original_volume, bgm_volume, bgm_ducking, audio_cleanup, graph):
    # 6. BGM track normalization, sequential join, fade in/out, and optional auto-ducking
    orig_vol = max(0.0, min(2.0, float(original_volume)))
    bgm_master_vol = max(0.0, min(2.0, float(bgm_volume)))
    cleanup_flt = ",afftdn=nf=-25,loudnorm=I=-16:TP=-1.5:LRA=11" if audio_cleanup else ""
    graph.append(f"{cur_a}volume={orig_vol:.4f}{cleanup_flt},atrim=duration={total_dur:.6f},asetpts=PTS-STARTPTS[orig]")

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
    return out_a, filter_complex


SHORT_RENDER_X264_MAX_SEC = 30.0


def select_studio_encoders(
    codec: str,
    total_dur: float,
    has_nvenc: bool,
    has_hevc_nvenc: bool = False,
) -> list[str]:
    """Pick FFmpeg video encoders. Short H.264 renders (<= 30s) default to libx264 to avoid GPU init overhead."""
    want_hevc = str(codec or "h264").lower() == "hevc"
    if want_hevc:
        return ["hevc_nvenc", "libx265"] if has_hevc_nvenc else ["libx265"]
    dur = float(total_dur or 0.0)
    if dur <= SHORT_RENDER_X264_MAX_SEC:
        return ["libx264", "h264_nvenc"] if has_nvenc else ["libx264"]
    return ["h264_nvenc", "libx264"] if has_nvenc else ["libx264"]


def _run_studio_ffmpeg_and_verify(*, inputs, filter_complex, cur_v, out_a, W, H, fps, total_dur, codec, quality, threads, out_path, on_progress, should_cancel, on_process):
    # 7. Run FFmpeg with H.264 or HEVC (short H.264 renders default to libx264; longer ones prefer NVENC)
    q_mode = str(quality or "standard").lower()
    encoders_to_try = select_studio_encoders(
        codec=codec,
        total_dur=total_dur,
        has_nvenc=detect_nvenc_available(),
        has_hevc_nvenc=detect_hevc_nvenc_available(),
    )
    last_err = ""

    for enc in encoders_to_try:
        cmd = [
            ffmpeg_bin(),
            "-hide_banner",
            "-v", "error",
            "-y",
            *inputs,
            "-filter_complex", filter_complex,
            "-map", cur_v,
            "-map", out_a,
            "-c:v", enc,
        ]
        # v1.6.0: Explicit VBR rate control & resolution-aware maxrate cap so exports stay compact.
        _short_dim = min(W, H)
        _cap_bps = 18_000_000 if _short_dim >= 2160 else (6_500_000 if _short_dim >= 1080 else (3_500_000 if _short_dim >= 720 else 2_000_000))
        if q_mode == "compact":
            _cap_bps = int(_cap_bps * 0.65)
        elif q_mode == "high":
            _cap_bps = int(_cap_bps * 1.25)
        _buf_bps = _cap_bps * 2
        if enc == "h264_nvenc":
            cq = {"high": "20", "standard": "22", "compact": "27"}.get(q_mode, "22")
            cmd.extend([*nvenc_gpu_args(), "-preset", "p4", "-rc", "vbr", "-cq", cq, "-b:v", "0", "-maxrate", str(_cap_bps), "-bufsize", str(_buf_bps)])
        elif enc == "libx264":
            crf = {"high": "20", "standard": "21", "compact": "26"}.get(q_mode, "21")
            cmd.extend(["-preset", "veryfast", "-crf", crf, "-maxrate", str(_cap_bps), "-bufsize", str(_buf_bps), "-threads", str(max(1, threads))])
        elif enc == "hevc_nvenc":
            cq = {"high": "24", "standard": "26", "compact": "31"}.get(q_mode, "26")
            cmd.extend([*nvenc_gpu_args(), "-preset", "p4", "-rc", "vbr", "-cq", cq, "-b:v", "0", "-maxrate", str(_cap_bps), "-bufsize", str(_buf_bps), "-tag:v", "hvc1"])
        else:  # libx265
            crf = {"high": "23", "standard": "25", "compact": "30"}.get(q_mode, "25")
            cmd.extend(["-preset", "veryfast", "-crf", crf, "-maxrate", str(_cap_bps), "-bufsize", str(_buf_bps), "-tag:v", "hvc1", "-x265-params", "log-level=error"])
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



def render_studio_project(
    *,
    clips: list[dict[str, Any]],
    audio_clips: list[dict[str, Any]],
    overlays: list[dict[str, Any]] | None = None,
    aspect_ratio: str,
    fill_mode: str,
    bgm_ducking: bool,
    original_volume: float,
    audio_cleanup: bool = False,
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
    fast_ver = _try_fast_studio_paths(
        clips=clips, audio_clips=audio_clips, overlays=overlays, probes=probes,
        has_clip_fx=has_clip_fx, aspect_ratio=aspect_ratio, fill_mode=fill_mode,
        bgm_ducking=bgm_ducking, original_volume=original_volume, audio_cleanup=audio_cleanup,
        quality=quality, resolution=resolution, fps=fps, codec=codec, work_dir=work_dir,
        out_path=out_path, threads=threads, on_progress=on_progress,
        should_cancel=should_cancel, on_process=on_process,
    )
    if fast_ver is not None:
        return fast_ver
    W, H = resolve_canvas(aspect_ratio, quality, probes[0].width, probes[0].height, resolution=resolution)
    fps = resolve_export_fps(fps, probes)
    inputs: list[str] = []
    graph: list[str] = []
    clip_input_indices, durs, frames_list, bgm_input_indices, bgm_probes, sub_input_indices, input_idx = (
        _register_clip_audio_sub_inputs(clips, probes, audio_clips, W=W, H=H, fps=fps, work_dir=work_dir, inputs=inputs, input_idx=0)
    )
    overlay_entries, input_idx = _register_overlay_inputs(overlays, W=W, H=H, work_dir=work_dir, inputs=inputs, input_idx=input_idx)
    if on_progress:
        on_progress(15)
    for i, (c, p, in_idx, d, frames) in enumerate(zip(clips, probes, clip_input_indices, durs, frames_list)):
        _append_clip_video_chain(i, c, p, in_idx, d, frames, W=W, H=H, fps=fps, fill_mode=fill_mode, sub_input_indices=sub_input_indices, graph=graph)
        _append_clip_audio_chain(i, c, p, in_idx, d, graph=graph)
    cur_v, cur_a, total_dur = _append_joins_and_overlays(clips, durs, overlay_entries, W=W, H=H, fps=fps, graph=graph)
    out_a, filter_complex = _append_bgm_mix_chain(
        audio_clips, bgm_input_indices, bgm_probes, cur_a=cur_a, total_dur=total_dur,
        original_volume=original_volume, bgm_volume=bgm_volume, bgm_ducking=bgm_ducking,
        audio_cleanup=audio_cleanup, graph=graph,
    )
    if on_progress:
        on_progress(30)
    return _run_studio_ffmpeg_and_verify(
        inputs=inputs, filter_complex=filter_complex, cur_v=cur_v, out_a=out_a,
        W=W, H=H, fps=fps, total_dur=total_dur, codec=codec, quality=quality,
        threads=threads, out_path=out_path, on_progress=on_progress,
        should_cancel=should_cancel, on_process=on_process,
    )

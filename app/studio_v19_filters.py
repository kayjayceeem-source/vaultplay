"""FFmpeg filter helpers for KeepPlay v1.9 Studio features:
- Video overlays + chroma key (colorkey)
- Multi-clip layouts (PiP, side-by-side split, top-bottom split)
- Overlay fades & animations (fade in/out, slide, zoom/pop)
- Timed transitions
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

_HEX_COLOR_RE = re.compile(r"^#?[0-9a-fA-F]{6}$")


def normalize_chroma_key(raw: Any) -> dict[str, Any]:
    """Validate and clamp chroma key settings to safe FFmpeg colorkey values."""
    if not isinstance(raw, dict):
        return {"enabled": False, "color": "#00ff00", "similarity": 0.25, "blend": 0.08}
    enabled = bool(raw.get("enabled", False))
    color_str = str(raw.get("color") or "#00ff00").strip()
    if not _HEX_COLOR_RE.match(color_str):
        color_str = "#00ff00"
    if not color_str.startswith("#"):
        color_str = "#" + color_str
    try:
        sim = float(raw.get("similarity", 0.25))
    except (TypeError, ValueError):
        sim = 0.25
    try:
        blend = float(raw.get("blend", 0.08))
    except (TypeError, ValueError):
        blend = 0.08
    return {
        "enabled": enabled,
        "color": color_str.lower(),
        "similarity": max(0.01, min(1.0, sim)),
        "blend": max(0.0, min(1.0, blend)),
    }


def build_chroma_key_filter(chroma_cfg: Any) -> str:
    """Return ',colorkey=0xRRGGBB:sim:blend' when enabled, else ''."""
    ck = normalize_chroma_key(chroma_cfg)
    if not ck["enabled"]:
        return ""
    hex_val = "0x" + ck["color"].lstrip("#")
    return f",colorkey={hex_val}:{ck['similarity']:.3f}:{ck['blend']:.3f}"


def build_video_overlay_filters(
    *,
    ov_k: int,
    oe: dict[str, Any],
    cur_v: str,
    W: int,
    H: int,
    fps: int,
    st_s: float,
    en_s: float,
    nv: str,
    extra_pre_filter: str = "",
    xy_expr: tuple[str, str] | None = None,
) -> list[str]:
    """Build FFmpeg filter_complex lines for a video overlay (with optional chroma key & fade/anim)."""
    oi = int(oe["idx"])
    op = max(0.05, min(1.0, float(oe.get("opacity", 1.0))))
    op_flt = f",colorchannelmixer=aa={op:.3f}" if op < 0.999 else ""
    ck_flt = build_chroma_key_filter(oe.get("chroma_key"))
    dur = max(0.05, en_s - st_s)

    if oe.get("w") is not None and oe.get("h") is not None:
        tw = max(2, min(W, int(round(float(oe["w"]) * W))))
        th = max(2, min(H, int(round(float(oe["h"]) * H))))
        ox_px = max(-tw + 2, min(W - 2, int(round((float(oe["x"]) - float(oe["w"]) / 2.0) * W))))
        oy_px = max(-th + 2, min(H - 2, int(round((float(oe["y"]) - float(oe["h"]) / 2.0) * H))))
        scale_flt = f"scale={tw}:{th}:flags=lanczos"
        x_s, y_s = xy_expr if xy_expr else (str(ox_px), str(oy_px))
    else:
        tw = max(32, min(W, int(round(W * 0.30 * float(oe.get("scale", 1.0))))))
        tw = tw - (tw % 2)
        ox_px = int(round(float(oe.get("x", 0.5)) * W))
        oy_px = int(round(float(oe.get("y", 0.5)) * H))
        scale_flt = f"scale={tw}:-2:force_original_aspect_ratio=decrease"
        x_s, y_s = xy_expr if xy_expr else (f"'{ox_px}-w/2'", f"'{oy_px}-h/2'")

    lbl = f"[ovvid_{ov_k}]"
    prep = (
        f"[{oi}:v]trim=duration={dur:.3f},setpts=PTS-STARTPTS+{st_s:.3f}/TB,"
        f"fps={fps},format=rgba,{scale_flt}{ck_flt}{op_flt}{extra_pre_filter}{lbl}"
    )
    comp = (
        f"{cur_v}{lbl}overlay=x={x_s}:y={y_s}:format=auto:eof_action=pass:"
        f"enable='between(t,{st_s:.3f},{en_s:.3f})',fps={fps},format=yuv420p,settb=AVTB{nv}"
    )
    return [prep, comp]


def register_video_overlay_input(
    ov: dict[str, Any],
    ov_i: int,
    *,
    st_sec: float,
    en_sec: float,
    ox: float,
    oy: float,
    oscale: float,
    inputs: list[str],
    input_idx: int,
) -> tuple[dict[str, Any] | None, int]:
    """Register a video overlay FFmpeg input and return (entry, next_input_idx)."""
    ov_path = Path(str(ov.get("path") or ""))
    if not ov_path.is_file():
        return None, input_idx
    ow = float(ov["w"]) if ov.get("w") is not None else None
    oh = float(ov["h"]) if ov.get("h") is not None else None
    inputs.extend(["-stream_loop", "-1", "-i", str(ov_path)])
    entry = {
        "kind": "video",
        "idx": input_idx,
        "order": ov_i,
        "z_index": int(ov.get("z_index") or 0),
        "start": st_sec,
        "end": en_sec,
        "x": ox,
        "y": oy,
        "w": max(0.05, min(1.0, ow)) if ow is not None else None,
        "h": max(0.05, min(1.0, oh)) if oh is not None else None,
        "scale": oscale,
        "opacity": max(0.05, min(1.0, float(ov.get("opacity") if ov.get("opacity") is not None else 1.0))),
        "chroma_key": normalize_chroma_key(ov.get("chroma_key")),
        "fade_in": float(ov.get("fade_in") or 0.0),
        "fade_out": float(ov.get("fade_out") or 0.0),
        "animation": str(ov.get("animation") or "none"),
    }
    return entry, input_idx + 1


LAYOUT_PRESETS: dict[str, dict[str, Any]] = {
    "pip_tr": {"label": "PiP 우상단", "x": 0.78, "y": 0.22, "w": 0.34, "h": 0.34},
    "pip_br": {"label": "PiP 우하단", "x": 0.78, "y": 0.78, "w": 0.34, "h": 0.34},
    "pip_tl": {"label": "PiP 좌상단", "x": 0.22, "y": 0.22, "w": 0.34, "h": 0.34},
    "pip_bl": {"label": "PiP 좌하단", "x": 0.22, "y": 0.78, "w": 0.34, "h": 0.34},
    "split_lr": {"label": "좌우 분할", "x": 0.75, "y": 0.50, "w": 0.50, "h": 1.00},
    "split_tb": {"label": "상하 분할", "x": 0.50, "y": 0.75, "w": 1.00, "h": 0.50},
}


def build_layout_overlay(
    preset_id: str,
    *,
    media_id: str,
    start_sec: float = 0.0,
    end_sec: float = 3.0,
    z_index: int = 1,
) -> dict[str, Any]:
    """Build a normalized video overlay spec for a named PiP or split layout preset."""
    key = (preset_id or "").strip().lower()
    if key not in LAYOUT_PRESETS:
        raise ValueError(f"Unknown layout preset: {preset_id}")
    p = LAYOUT_PRESETS[key]
    st = max(0.0, float(start_sec))
    en = max(st + 0.1, float(end_sec))
    return {
        "kind": "video",
        "layout": key,
        "media_id": media_id,
        "start_sec": st,
        "end_sec": en,
        "x": p["x"],
        "y": p["y"],
        "w": p["w"],
        "h": p["h"],
        "scale": 1.0,
        "opacity": 1.0,
        "z_index": int(z_index),
    }


OVERLAY_ANIMATIONS = ("none", "fade", "slide_up", "slide_down", "slide_left", "slide_right", "pop", "zoom_in")


def build_overlay_fade_filter(
    st_s: float,
    en_s: float,
    fade_in: float = 0.0,
    fade_out: float = 0.0,
    animation: str = "none",
    *,
    is_still: bool = True,
) -> str:
    """Return FFmpeg alpha fade filter chain for an overlay."""
    dur = max(0.05, en_s - st_s)
    anim = str(animation or "none").strip().lower()
    fi = max(0.0, min(dur * 0.5, float(fade_in or 0.0)))
    fo = max(0.0, min(dur * 0.5, float(fade_out or 0.0)))
    if anim in ("fade", "pop", "zoom_in") and fi <= 0.001 and fo <= 0.001:
        fi = min(0.35, dur * 0.35)
        fo = min(0.35, dur * 0.35)
    parts: list[str] = []
    if fi > 0.01:
        parts.append(f"fade=t=in:st={st_s:.3f}:d={fi:.3f}:alpha=1")
    if fo > 0.01:
        fo_st = max(st_s, en_s - fo)
        parts.append(f"fade=t=out:st={fo_st:.3f}:d={fo:.3f}:alpha=1")
    return ("," + ",".join(parts)) if parts else ""


def build_overlay_anim_xy(
    base_x: str,
    base_y: str,
    st_s: float,
    animation: str,
    W: int,
    H: int,
    anim_dur: float = 0.40,
) -> tuple[str, str]:
    """Return FFmpeg overlay (x, y) expressions implementing smooth slide animations."""
    anim = str(animation or "none").strip().lower()
    d = max(0.05, float(anim_dur))
    prog = f"min(1\\,max(0\\,(t-{st_s:.3f})/{d:.3f}))"
    rem = f"(1-{prog})"
    dx = max(24, int(round(W * 0.12)))
    dy = max(24, int(round(H * 0.12)))
    bx = base_x.strip("'")
    by = base_y.strip("'")
    if anim == "slide_up":
        return f"'{bx}'", f"'{by}+{dy}*{rem}'"
    if anim == "slide_down":
        return f"'{bx}'", f"'{by}-{dy}*{rem}'"
    if anim == "slide_left":
        return f"'{bx}+{dx}*{rem}'", f"'{by}'"
    if anim == "slide_right":
        return f"'{bx}-{dx}*{rem}'", f"'{by}'"
    return base_x, base_y


def build_text_overlay_animated_filters(
    *,
    ov_k: int,
    oe: dict[str, Any],
    cur_v: str,
    W: int,
    H: int,
    fps: int,
    st_s: float,
    en_s: float,
    nv: str,
) -> list[str]:
    """Build FFmpeg filters for a text overlay with optional fade in/out and slide animation."""
    oi = int(oe["idx"])
    fi = float(oe.get("fade_in") or 0.0)
    fo = float(oe.get("fade_out") or 0.0)
    anim = str(oe.get("animation") or "none").lower()
    fade_flt = build_overlay_fade_filter(st_s, en_s, fi, fo, anim)
    x_e, y_e = build_overlay_anim_xy("0", "0", st_s, anim, W, H)
    if not fade_flt and anim in ("none", ""):
        return [
            f"{cur_v}[{oi}:v]overlay=0:0:format=auto:eof_action=repeat:"
            f"enable='between(t,{st_s:.3f},{en_s:.3f})',fps={fps},format=yuv420p,settb=AVTB{nv}"
        ]
    dur = max(0.05, en_s - st_s)
    lbl = f"[ovtxt_{ov_k}]"
    prep = f"[{oi}:v]loop=loop=-1:size=1:start=0,fps={fps},trim=duration={en_s + 0.1:.3f},format=rgba{fade_flt}{lbl}"
    comp = (
        f"{cur_v}{lbl}overlay=x={x_e}:y={y_e}:format=auto:eof_action=pass:"
        f"enable='between(t,{st_s:.3f},{en_s:.3f})',fps={fps},format=yuv420p,settb=AVTB{nv}"
    )
    return [prep, comp]


XFADE_TRANSITIONS: dict[str, str] = {
    "crossfade": "fade",
    "fade": "fade",
    "fade_black": "fadeblack",
    "fade_white": "fadewhite",
    "wipe_left": "wipeleft",
    "wipe_right": "wiperight",
    "slide_left": "slideleft",
    "slide_right": "slideright",
    "dissolve": "dissolve",
}


def resolve_xfade_name(tr_type: str) -> str:
    """Map a Studio transition ID to a safe FFmpeg xfade transition name."""
    return XFADE_TRANSITIONS.get(str(tr_type or "cut").strip().lower(), "fade")


def clamp_transition_duration(tr_dur: float, prev_dur: float, next_dur: float) -> float:
    """Clamp transition duration to [0.0, 3.0] and at most 49% of either neighbor clip."""
    req = max(0.0, min(3.0, float(tr_dur or 0.0)))
    cap = max(0.0, min(float(prev_dur), float(next_dur)) * 0.49)
    return min(req, cap)

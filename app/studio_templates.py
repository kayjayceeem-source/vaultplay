"""Portable Studio template export/import with strict sanitization (Feature 5).

Privacy & security:
- Export strips all user-specific media_id, overlay_asset_id, and local paths.
- Import validates schema version, caps payload size & overlay count, and clamps all numbers.
"""
from __future__ import annotations

import math
import re
from typing import Any

TEMPLATE_SCHEMA = "keepplay.studio.template.v1"
MAX_TEMPLATE_BYTES = 64 * 1024
MAX_TEMPLATE_OVERLAYS = 30
_ALLOWED_ASPECTS = {"auto", "source", "original", "16:9", "9:16", "1:1", "4:3"}
# Keep in sync with StudioRenderRequest and StudioOverlay.
_ALLOWED_FILLS = {"blur", "letterbox", "cover"}
_ALLOWED_TRANSITIONS = {
    "cut", "crossfade", "fade_black", "fade_white", "wipe_left", "wipe_right",
    "slide_left", "slide_right", "dissolve",
}
_ALLOWED_ANIMS = {"none", "fade", "slide_up", "slide_down", "slide_left", "slide_right", "pop", "zoom_in"}
_HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


class TemplateValidationError(ValueError):
    """Raised when an imported Studio template fails schema validation."""


def _clamp_f(val: Any, lo: float, hi: float, default: float) -> float:
    try:
        n = float(val)
    except (TypeError, ValueError, OverflowError):
        return default
    if n != n or n == float("inf") or n == float("-inf"):
        return default
    return max(lo, min(hi, n))


def _z_index(val: Any) -> int:
    if val is None:
        return 0
    error = TemplateValidationError("z_index는 유한한 숫자여야 합니다.")
    if isinstance(val, bool) or not isinstance(val, (int, float, str)):
        raise error
    try:
        if isinstance(val, int):
            n = val
        else:
            if isinstance(val, str) and not val.strip():
                raise error
            f = float(val)
            if not math.isfinite(f):
                raise error
            n = int(f)
    except (TypeError, ValueError, OverflowError) as exc:
        raise error from exc
    return max(0, min(100, n))


def _sanitize_overlay(ov: Any) -> dict[str, Any] | None:
    if not isinstance(ov, dict):
        return None
    kind = str(ov.get("kind") or "text").strip().lower()
    if kind == "subtitle":
        kind = "text"  # older templates stored captions as separate subtitle overlays
    if kind != "text":
        return None
    st = _clamp_f(ov.get("start_sec"), 0.0, 3600.0, 0.0)
    en = _clamp_f(ov.get("end_sec"), st + 0.1, 3600.0, st + 3.0)
    # Rounding and the 3600 s ceiling must not collapse the interval.
    if round(en, 3) <= round(st, 3) or round(en, 3) > 3600.0:
        raise TemplateValidationError("오버레이 종료 시간은 시작 시간보다 커야 합니다.")
    color = str(ov.get("color") or "#ffffff").strip()
    if not _HEX_RE.match(color):
        color = "#ffffff"
    anim = str(ov.get("animation") or "none").strip().lower()
    if anim not in _ALLOWED_ANIMS:
        anim = "none"
    return {
        "kind": kind,
        "text": str(ov.get("text") or "")[:160],
        "start_sec": round(st, 3),
        "end_sec": round(en, 3),
        "x": round(_clamp_f(ov.get("x"), 0.0, 1.0, 0.5), 4),
        "y": round(_clamp_f(ov.get("y"), 0.0, 1.0, 0.5), 4),
        "w": round(_clamp_f(ov.get("w"), 0.05, 1.0, 0.4), 4) if ov.get("w") is not None else None,
        "h": round(_clamp_f(ov.get("h"), 0.05, 1.0, 0.2), 4) if ov.get("h") is not None else None,
        "scale": round(_clamp_f(ov.get("scale"), 0.15, 3.5, 1.0), 3),
        "opacity": round(_clamp_f(ov.get("opacity"), 0.05, 1.0, 1.0), 3),
        "color": color.lower(),
        "z_index": _z_index(ov.get("z_index")),
        "fade_in": round(_clamp_f(ov.get("fade_in"), 0.0, 5.0, 0.0), 3),
        "fade_out": round(_clamp_f(ov.get("fade_out"), 0.0, 5.0, 0.0), 3),
        "animation": anim,
    }


def export_studio_template(project: dict[str, Any]) -> dict[str, Any]:
    """Export a portable, media-free Studio template from a project dict."""
    if not isinstance(project, dict):
        raise TemplateValidationError("프로젝트 데이터가 올바르지 않습니다.")
    ar = str(project.get("aspect_ratio") or "16:9")
    if ar not in _ALLOWED_ASPECTS:
        ar = "16:9"
    fm = str(project.get("fill_mode") or "blur")
    if fm == "black":  # legacy template value for black letterbox bars
        fm = "letterbox"
    if fm not in _ALLOWED_FILLS:
        fm = "blur"
    tr = str(project.get("default_transition") or "cut")
    if tr not in _ALLOWED_TRANSITIONS:
        tr = "cut"
    tr_dur = round(_clamp_f(project.get("default_transition_duration"), 0.0, 3.0, 0.6 if tr != "cut" else 0.0), 2)
    raw_ovs = project.get("overlays") if isinstance(project.get("overlays"), list) else []
    clean_ovs = [s for s in (_sanitize_overlay(o) for o in raw_ovs[:MAX_TEMPLATE_OVERLAYS]) if s is not None]
    return {
        "schema": TEMPLATE_SCHEMA,
        "name": str(project.get("name") or "KeepPlay 템플릿")[:80],
        "aspect_ratio": ar,
        "fill_mode": fm,
        "default_transition": tr,
        "default_transition_duration": tr_dur,
        "overlays": clean_ovs,
    }


def import_studio_template(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize an imported Studio template JSON object."""
    if not isinstance(payload, dict):
        raise TemplateValidationError("템플릿 JSON 객체가 필요합니다.")
    if payload.get("schema") != TEMPLATE_SCHEMA:
        raise TemplateValidationError("지원하지 않는 템플릿 형식입니다.")
    raw_ovs = payload.get("overlays", [])
    if not isinstance(raw_ovs, list) or len(raw_ovs) > MAX_TEMPLATE_OVERLAYS:
        raise TemplateValidationError(f"오버레이는 최대 {MAX_TEMPLATE_OVERLAYS}개까지 가져올 수 있습니다.")
    for ov in raw_ovs:
        if isinstance(ov, dict) and str(ov.get("kind") or "").strip().lower() == "layout":
            raise TemplateValidationError("지원하지 않는 오버레이 종류입니다: layout")
    return export_studio_template(payload)

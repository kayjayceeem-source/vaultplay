"""Registry for Studio overlay types (text, subtitle, image, blur, video, pen, layout, etc.).

To add a new Studio overlay type, call `register_overlay_type(...)` with a
validator, UI label/category, and optional render/filter hooks.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass(frozen=True)
class StudioOverlaySpec:
    kind: str
    validate: Callable[[dict[str, Any]], dict[str, Any]]
    render_asset: Callable[..., Any] | None = None
    build_filter: Callable[..., str] | None = None
    description: str = ""
    label: str = ""
    category: str = "basic"
    default_props: dict[str, Any] = field(default_factory=dict)


_OVERLAYS: dict[str, StudioOverlaySpec] = {}


def register_overlay_type(
    kind: str,
    *,
    validate: Callable[[dict[str, Any]], dict[str, Any]],
    render_asset: Callable[..., Any] | None = None,
    build_filter: Callable[..., str] | None = None,
    description: str = "",
    label: str = "",
    category: str = "basic",
    default_props: dict[str, Any] | None = None,
) -> StudioOverlaySpec:
    key = kind.strip().lower()
    spec = StudioOverlaySpec(
        kind=key,
        validate=validate,
        render_asset=render_asset,
        build_filter=build_filter,
        description=description,
        label=label or key,
        category=category or "basic",
        default_props=dict(default_props or {}),
    )
    _OVERLAYS[key] = spec
    return spec


def get_overlay_spec(kind: str) -> StudioOverlaySpec | None:
    return _OVERLAYS.get((kind or "").strip().lower())


def list_overlay_types() -> list[StudioOverlaySpec]:
    return list(_OVERLAYS.values())


def validate_overlay_item(item: dict[str, Any]) -> dict[str, Any]:
    """Validate an overlay dict through its registered spec (falls back to shallow copy)."""
    if not isinstance(item, dict):
        raise ValueError("overlay item must be a dict")
    spec = get_overlay_spec(str(item.get("kind") or "text"))
    if spec is None:
        return dict(item)
    return spec.validate(item)


def serialize_overlay_types() -> list[dict[str, Any]]:
    """Return UI-safe metadata for the Studio overlay menu."""
    return [
        {
            "kind": s.kind,
            "label": s.label,
            "category": s.category,
            "description": s.description,
            "default_props": dict(s.default_props),
        }
        for s in _OVERLAYS.values()
    ]


def _passthrough_validator(item: dict[str, Any]) -> dict[str, Any]:
    return dict(item)


# Built-in Studio overlay types
register_overlay_type("text", validate=_passthrough_validator, label="텍스트", category="basic", description="Styled text box overlay")
register_overlay_type("subtitle", validate=_passthrough_validator, label="자막", category="basic", description="Timed subtitle/caption overlay")
register_overlay_type("image", validate=_passthrough_validator, label="이미지·스티커", category="basic", description="PNG/image sticker overlay")
register_overlay_type("blur", validate=_passthrough_validator, label="블러", category="basic", description="Timed rectangular blur region")

def _validate_video_overlay(item: dict[str, Any]) -> dict[str, Any]:
    out = dict(item)
    out["kind"] = "video"
    ck = out.get("chroma_key")
    if isinstance(ck, dict):
        col = str(ck.get("color") or "#00ff00").strip()
        if not col.startswith("#") or len(col) != 7:
            col = "#00ff00"
        out["chroma_key"] = {
            "enabled": bool(ck.get("enabled", False)),
            "color": col.lower(),
            "similarity": max(0.01, min(1.0, float(ck.get("similarity", 0.25)))),
            "blend": max(0.0, min(1.0, float(ck.get("blend", 0.08)))),
        }
    return out


register_overlay_type(
    "video",
    validate=_validate_video_overlay,
    label="비디오 · 크로마키",
    category="advanced",
    description="Video-in-video overlay with optional chroma key",
    default_props={"w": 0.32, "h": 0.32, "chroma_key": {"enabled": False, "color": "#00ff00", "similarity": 0.25, "blend": 0.08}},
)

register_overlay_type(
    "layout",
    validate=_passthrough_validator,
    label="레이아웃 (PiP·분할)",
    category="advanced",
    description="Picture-in-picture and split-screen layout presets",
    default_props={"preset": "pip_br"},
)

register_overlay_type(
    "pen",
    validate=_passthrough_validator,
    label="펜 그리기",
    category="advanced",
    description="Freehand pen drawing overlay saved as transparent PNG",
    default_props={"x": 0.5, "y": 0.5, "w": 1.0, "h": 1.0},
)

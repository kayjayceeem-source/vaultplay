"""KeepPlay v1.3.0 M2C — Strict Color Grading & Timed Video Blur/Mosaic schemas and safe renderers.

All parameters pass strict Pydantic validation (bool rejected, NaN/inf rejected,
hard numeric clamping, enum allowlists). FFmpeg filtergraphs NEVER interpolate
any user-controlled strings.
"""

from __future__ import annotations

import math
from typing import Any, Literal

import numpy as np
from PIL import Image, ImageEnhance
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

COLOR_PRESET_VALUES: dict[str, dict[str, float]] = {
    "original": {"brightness": 0.0, "contrast": 0.0, "saturation": 1.0, "temperature": 0.0},
    "vivid": {"brightness": 0.05, "contrast": 0.18, "saturation": 1.35, "temperature": 0.05},
    "warm": {"brightness": 0.04, "contrast": 0.06, "saturation": 1.12, "temperature": 0.38},
    "cinematic": {"brightness": -0.04, "contrast": 0.24, "saturation": 0.85, "temperature": -0.18},
    "bw": {"brightness": 0.0, "contrast": 0.18, "saturation": 0.0, "temperature": 0.0},
}

MAX_TIMED_BLUR_REGIONS = 20
MAX_TIMED_BLUR_DURATION_SEC = 3600.0


def reject_bool(value: Any) -> Any:
    """Reject Python bool where a strict number is expected (bool is a subclass of int)."""
    if isinstance(value, bool):
        raise ValueError("불리언 값은 숫자로 허용되지 않습니다.")
    return value


def _finite_float(value: Any, lo: float, hi: float, default: float = 0.0) -> float:
    try:
        if isinstance(value, bool):
            return default
        v = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(v):
        return default
    return max(lo, min(hi, v))


class ColorGradePayload(BaseModel):
    """Strict color grading parameters for both Photo and Video."""

    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    brightness: float = Field(default=0.0, ge=-1.0, le=1.0, allow_inf_nan=False)
    contrast: float = Field(default=0.0, ge=-1.0, le=1.0, allow_inf_nan=False)
    saturation: float = Field(default=1.0, ge=0.0, le=2.0, allow_inf_nan=False)
    temperature: float = Field(default=0.0, ge=-1.0, le=1.0, allow_inf_nan=False)
    preset: Literal["original", "vivid", "warm", "cinematic", "bw"] = "original"

    @field_validator("brightness", "contrast", "saturation", "temperature", mode="before")
    @classmethod
    def _no_bool(cls, v: Any) -> Any:
        return reject_bool(v)


class TimedBlurRegion(BaseModel):
    """Strict timed rectangular blur/mosaic region in normalized [0..1] video coordinates."""

    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    start: float = Field(ge=0.0, le=MAX_TIMED_BLUR_DURATION_SEC, allow_inf_nan=False)
    end: float = Field(gt=0.0, le=MAX_TIMED_BLUR_DURATION_SEC, allow_inf_nan=False)
    x: float = Field(ge=0.0, le=0.98, allow_inf_nan=False)
    y: float = Field(ge=0.0, le=0.98, allow_inf_nan=False)
    w: float = Field(ge=0.02, le=1.0, allow_inf_nan=False)
    h: float = Field(ge=0.02, le=1.0, allow_inf_nan=False)
    strength: int = Field(default=16, ge=4, le=40)
    mode: Literal["blur", "mosaic"] = "blur"

    @field_validator("start", "end", "x", "y", "w", "h", "strength", mode="before")
    @classmethod
    def _no_bool(cls, v: Any) -> Any:
        return reject_bool(v)

    @model_validator(mode="after")
    def _check_bounds(self) -> "TimedBlurRegion":
        if self.end <= self.start:
            raise ValueError("블러 종료 시간은 시작 시간보다 커야 합니다.")
        if self.x + self.w > 1.001 or self.y + self.h > 1.001:
            raise ValueError("블러 영역은 화면 범위(0..1) 안에 있어야 합니다.")
        return self


def is_neutral_color(color: dict[str, Any] | ColorGradePayload | None) -> bool:
    """Return True if color grading has no visible effect."""
    if color is None:
        return True
    d = color.model_dump() if isinstance(color, BaseModel) else dict(color)
    b = _finite_float(d.get("brightness", 0.0), -1.0, 1.0, 0.0)
    c = _finite_float(d.get("contrast", 0.0), -1.0, 1.0, 0.0)
    s = _finite_float(d.get("saturation", 1.0), 0.0, 2.0, 1.0)
    t = _finite_float(d.get("temperature", 0.0), -1.0, 1.0, 0.0)
    return (
        abs(b) < 1e-4
        and abs(c) < 1e-4
        and abs(s - 1.0) < 1e-4
        and abs(t) < 1e-4
    )


def build_ffmpeg_color_filters(color: dict[str, Any] | ColorGradePayload | None) -> list[str]:
    """Build safe FFmpeg eq + colorbalance filter expressions from strictly clamped numbers.

    No user-controlled string is ever interpolated into the filtergraph.
    """
    if is_neutral_color(color):
        return []
    d = color.model_dump() if isinstance(color, BaseModel) else dict(color)  # type: ignore[arg-type]
    b = _finite_float(d.get("brightness", 0.0), -1.0, 1.0, 0.0)
    c = _finite_float(d.get("contrast", 0.0), -1.0, 1.0, 0.0)
    s = _finite_float(d.get("saturation", 1.0), 0.0, 2.0, 1.0)
    t = _finite_float(d.get("temperature", 0.0), -1.0, 1.0, 0.0)

    filters: list[str] = []
    if abs(b) >= 1e-4 or abs(c) >= 1e-4 or abs(s - 1.0) >= 1e-4:
        ff_b = max(-0.45, min(0.45, b * 0.35))
        ff_c = max(0.35, min(2.0, 1.0 + c * 0.65))
        ff_s = max(0.0, min(2.5, s))
        filters.append(f"eq=brightness={ff_b:.4f}:contrast={ff_c:.4f}:saturation={ff_s:.4f}")
    if abs(t) >= 1e-4:
        rs = max(-0.35, min(0.35, t * 0.25))
        gs = max(-0.08, min(0.08, t * 0.03))
        bs = max(-0.35, min(0.35, -t * 0.25))
        filters.append(f"colorbalance=rs={rs:.4f}:gs={gs:.4f}:bs={bs:.4f}")
    return filters


def build_ffmpeg_timed_blur_chain(
    src_label: str,
    idx_prefix: str,
    regions: list[dict[str, Any] | TimedBlurRegion] | None,
    canvas_w: int,
    canvas_h: int,
) -> tuple[list[str], str]:
    """Build safe FFmpeg filter_complex lines for timed rectangular blur/mosaic overlays.

    Every coordinate, radius, and timestamp is strictly validated and formatted as a
    plain integer or fixed-precision float. No user strings are ever interpolated.
    """
    if not regions or canvas_w < 8 or canvas_h < 8:
        return [], src_label

    lines: list[str] = []
    cur = src_label
    safe_regions = regions[:MAX_TIMED_BLUR_REGIONS]

    for r_i, raw in enumerate(safe_regions):
        d = raw.model_dump() if isinstance(raw, BaseModel) else dict(raw)
        start = _finite_float(d.get("start", 0.0), 0.0, MAX_TIMED_BLUR_DURATION_SEC, 0.0)
        end = _finite_float(d.get("end", 0.0), 0.0, MAX_TIMED_BLUR_DURATION_SEC, 0.0)
        if end <= start + 1e-3:
            continue

        nx = _finite_float(d.get("x", 0.0), 0.0, 0.98, 0.0)
        ny = _finite_float(d.get("y", 0.0), 0.0, 0.98, 0.0)
        nw = _finite_float(d.get("w", 0.2), 0.02, 1.0, 0.2)
        nh = _finite_float(d.get("h", 0.2), 0.02, 1.0, 0.2)
        strength = int(_finite_float(d.get("strength", 16), 4, 40, 16))
        mode = "mosaic" if str(d.get("mode", "blur")).lower() == "mosaic" else "blur"

        rx = max(0, min(canvas_w - 4, int(round(nx * canvas_w))))
        ry = max(0, min(canvas_h - 4, int(round(ny * canvas_h))))
        rw = max(4, min(canvas_w - rx, int(round(nw * canvas_w))))
        rh = max(4, min(canvas_h - ry, int(round(nh * canvas_h))))
        # Make even for yuv420p compatibility
        rx = rx - (rx % 2)
        ry = ry - (ry % 2)
        rw = max(4, rw - (rw % 2))
        rh = max(4, rh - (rh % 2))
        if rx + rw > canvas_w:
            rw = max(4, (canvas_w - rx) - ((canvas_w - rx) % 2))
        if ry + rh > canvas_h:
            rh = max(4, (canvas_h - ry) - ((canvas_h - ry) % 2))

        base_lbl = f"[tb_b_{idx_prefix}_{r_i}]"
        roi_lbl = f"[tb_r_{idx_prefix}_{r_i}]"
        fx_lbl = f"[tb_f_{idx_prefix}_{r_i}]"
        out_lbl = f"[tb_o_{idx_prefix}_{r_i}]"

        lines.append(f"{cur}split=2{base_lbl}{roi_lbl}")
        _build_ffmpeg_timed_blur_chain_part(fx_lbl, lines, mode, rh, roi_lbl, rw, rx, ry, strength)
        lines.append(
            f"{base_lbl}{fx_lbl}overlay=x={rx}:y={ry}:enable='between(t,{start:.3f},{end:.3f})'{out_lbl}"
        )
        cur = out_lbl

    return lines, cur


def apply_photo_color_grade(img: Image.Image, color: dict[str, Any] | ColorGradePayload | None) -> Image.Image:
    """Apply brightness, contrast, saturation, and color temperature to a Pillow image."""
    if is_neutral_color(color):
        return img
    d = color.model_dump() if isinstance(color, BaseModel) else dict(color)  # type: ignore[arg-type]
    b = _finite_float(d.get("brightness", 0.0), -1.0, 1.0, 0.0)
    c = _finite_float(d.get("contrast", 0.0), -1.0, 1.0, 0.0)
    s = _finite_float(d.get("saturation", 1.0), 0.0, 2.0, 1.0)
    t = _finite_float(d.get("temperature", 0.0), -1.0, 1.0, 0.0)

    has_alpha = img.mode in ("RGBA", "LA")
    alpha_band = img.getchannel("A") if has_alpha else None
    rgb = img.convert("RGB")

    if abs(b) >= 1e-4:
        rgb = ImageEnhance.Brightness(rgb).enhance(max(0.2, min(2.0, 1.0 + b * 0.6)))
    if abs(c) >= 1e-4:
        rgb = ImageEnhance.Contrast(rgb).enhance(max(0.2, min(2.2, 1.0 + c * 0.7)))
    if abs(s - 1.0) >= 1e-4:
        rgb = ImageEnhance.Color(rgb).enhance(max(0.0, min(2.5, s)))
    if abs(t) >= 1e-4:
        arr = np.asarray(rgb, dtype=np.float32)
        arr = arr.copy()
        arr[:, :, 0] = np.clip(arr[:, :, 0] + t * 28.0, 0.0, 255.0)
        arr[:, :, 1] = np.clip(arr[:, :, 1] + t * 4.0, 0.0, 255.0)
        arr[:, :, 2] = np.clip(arr[:, :, 2] - t * 28.0, 0.0, 255.0)
        rgb = Image.fromarray(arr.astype(np.uint8), mode="RGB")

    if alpha_band is not None:
        rgb.putalpha(alpha_band)
    return rgb


def _build_ffmpeg_timed_blur_chain_part(fx_lbl, lines, mode, rh, roi_lbl, rw, rx, ry, strength):
    if mode == "mosaic":
        blk = max(4, min(32, strength))
        dw = max(2, rw // blk)
        dh = max(2, rh // blk)
        lines.append(
            f"{roi_lbl}crop={rw}:{rh}:{rx}:{ry},"
            f"scale={dw}:{dh}:flags=area,"
            f"scale={rw}:{rh}:flags=neighbor{fx_lbl}"
        )
    else:
        # boxblur luma_radius must be <= min(w,h)/2; chroma_radius <= min(w,h)/4 for yuv420p
        max_lr = max(1, (min(rw, rh) // 2) - 1)
        lr = max(1, min(strength, max_lr))
        # Chroma radius limit depends on the chroma plane size. For yuv420p a 4px
        # region side means a 2px chroma plane, where FFmpeg only accepts cr=0
        # ("must be >= 0 and < 1"). Allow 0 instead of forcing >= 1 so tiny
        # regions (e.g. 0.02x0.02 on 320x180) never fail the render.
        shorter = min(rw, rh)
        max_cr = max(0, (shorter // 4) - 1)
        if shorter < 6:
            max_cr = 0
        cr = max(0, min(lr, max_cr))
        lines.append(
            f"{roi_lbl}crop={rw}:{rh}:{rx}:{ry},"
            f"boxblur=lr={lr}:lp=2:cr={cr}:cp=1{fx_lbl}"
        )


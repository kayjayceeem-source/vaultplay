"""Gaussian blur and iOS-style perspective/tilt transforms for KeepPlay Photo FullQuickEdit."""

from __future__ import annotations

import math
from typing import Any

from PIL import Image, ImageDraw, ImageFilter

# Safety limits (v1.2.1 lesson): cap both max edge and max total pixels before
# allocating intermediate RGBA/mask buffers for perspective or blur.
MAX_EDIT_EDGE = 3840
MAX_EDIT_PIXELS = 3840 * 2160

MAX_BLUR_STROKES = 200
MAX_STROKE_POINTS = 1000
MAX_BLUR_RECTS = 100


def cap_edit_dimensions(img: Image.Image) -> Image.Image:
    """Downscale proportionally if image exceeds MAX_EDIT_EDGE or MAX_EDIT_PIXELS."""
    w, h = int(img.width), int(img.height)
    if w <= 0 or h <= 0:
        raise ValueError("이미지 크기가 올바르지 않습니다.")
    scale = 1.0
    if max(w, h) > MAX_EDIT_EDGE:
        scale = min(scale, MAX_EDIT_EDGE / float(max(w, h)))
    if (w * scale) * (h * scale) > MAX_EDIT_PIXELS:
        scale = min(scale, math.sqrt(MAX_EDIT_PIXELS / float(w * h)))
    if scale >= 0.9999:
        return img
    nw = max(1, min(MAX_EDIT_EDGE, int(math.floor(w * scale))))
    nh = max(1, min(MAX_EDIT_EDGE, int(math.floor(h * scale))))
    while nw * nh > MAX_EDIT_PIXELS and (nw > 1 or nh > 1):
        nw = max(1, int(math.floor(nw * 0.98)))
        nh = max(1, int(math.floor(nh * 0.98)))
    return img.resize((nw, nh), Image.Resampling.LANCZOS)


def _check_finite(val: float, name: str, lo: float, hi: float) -> float:
    f = float(val)
    if not math.isfinite(f) or f < lo or f > hi:
        raise ValueError(f"{name} 값이 유효 범위({lo}..{hi})를 벗어났습니다.")
    return f


def _solve_linear_8(a: list[list[float]], b: list[float]) -> list[float]:
    """Solve 8x8 linear system Ax = b via Gaussian elimination with partial pivoting."""
    n = 8
    mat = [row[:] + [b[i]] for i, row in enumerate(a)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(mat[r][col]))
        if abs(mat[piv][col]) < 1e-12:
            raise ValueError("원근 변환 행렬을 계산할 수 없습니다.")
        if piv != col:
            mat[col], mat[piv] = mat[piv], mat[col]
        div = mat[col][col]
        for j in range(col, n + 1):
            mat[col][j] /= div
        for r in range(n):
            if r == col:
                continue
            factor = mat[r][col]
            if factor != 0.0:
                for j in range(col, n + 1):
                    mat[r][j] -= factor * mat[col][j]
    return [mat[i][n] for i in range(n)]


def _perspective_coeffs(
    dst_pts: list[tuple[float, float]],
    src_pts: list[tuple[float, float]],
) -> tuple[float, ...]:
    """Compute Pillow Image.Transform.PERSPECTIVE 8-tuple mapping dst (x,y) -> src (u,v)."""
    a: list[list[float]] = []
    b: list[float] = []
    for (x, y), (u, v) in zip(dst_pts, src_pts):
        a.append([x, y, 1.0, 0.0, 0.0, 0.0, -u * x, -u * y])
        b.append(u)
        a.append([0.0, 0.0, 0.0, x, y, 1.0, -v * x, -v * y])
        b.append(v)
    return tuple(_solve_linear_8(a, b))


def _project_point_3d(
    x: float,
    y: float,
    cx: float,
    cy: float,
    focal: float,
    rot_z: float,
    rot_y: float,
    rot_x: float,
) -> tuple[float, float]:
    """Project image-plane point (x, y) under 3D straighten(Z) + horizontal(Y) + vertical(X) tilt."""
    dx = x - cx
    dy = y - cy
    dz = 0.0

    # 1. Z-axis straighten (clockwise positive in screen coords)
    cz, sz = math.cos(rot_z), math.sin(rot_z)
    x1 = dx * cz - dy * sz
    y1 = dx * sz + dy * cz
    z1 = dz

    # 2. Y-axis horizontal perspective tilt
    cy_r, sy_r = math.cos(rot_y), math.sin(rot_y)
    x2 = x1 * cy_r + z1 * sy_r
    y2 = y1
    z2 = -x1 * sy_r + z1 * cy_r

    # 3. X-axis vertical perspective tilt
    cx_r, sx_r = math.cos(rot_x), math.sin(rot_x)
    x3 = x2
    y3 = y2 * cx_r - z2 * sx_r
    z3 = y2 * sx_r + z2 * cx_r

    denom = max(1e-4, focal - z3)
    scale = focal / denom
    return (cx + x3 * scale, cy + y3 * scale)


def _point_in_convex_quad(
    px: float,
    py: float,
    quad: list[tuple[float, float]],
    center: tuple[float, float],
) -> bool:
    """Return True iff (px, py) lies strictly on the same side of all 4 edges as center."""
    cx, cy = center
    for i in range(4):
        ax, ay = quad[i]
        bx, by = quad[(i + 1) % 4]
        ex, ey = bx - ax, by - ay
        c_cross = ex * (cy - ay) - ey * (cx - ax)
        p_cross = ex * (py - ay) - ey * (px - ax)
        if c_cross == 0.0:
            return False
        if (p_cross * c_cross) <= 0.0:
            return False
    return True


def compute_inscribed_scale(
    w: float,
    h: float,
    quad: list[tuple[float, float]],
) -> float:
    """Largest centered scale s in (0, 1] such that R(s) fits inside transformed quad."""
    cx, cy = w * 0.5, h * 0.5
    lo, hi = 0.05, 1.0
    for _ in range(28):
        mid = 0.5 * (lo + hi)
        hw = 0.5 * w * mid
        hh = 0.5 * h * mid
        corners = [
            (cx - hw, cy - hh),
            (cx + hw, cy - hh),
            (cx + hw, cy + hh),
            (cx - hw, cy + hh),
        ]
        if all(_point_in_convex_quad(px, py, quad, (cx, cy)) for px, py in corners):
            lo = mid
        else:
            hi = mid
    # Tiny safety margin so rounding never touches an outside black pixel
    return max(0.05, lo * 0.996)


def apply_perspective_tilt(
    img: Image.Image,
    *,
    straighten: float = 0.0,
    horizontal: float = 0.0,
    vertical: float = 0.0,
) -> Image.Image:
    """Apply straighten + horizontal/vertical perspective tilt with auto-fitted inscribed crop."""
    st = _check_finite(straighten, "straighten", -45.0, 45.0)
    hz = _check_finite(horizontal, "horizontal", -30.0, 30.0)
    vt = _check_finite(vertical, "vertical", -30.0, 30.0)

    if abs(st) < 1e-4 and abs(hz) < 1e-4 and abs(vt) < 1e-4:
        return img

    img = cap_edit_dimensions(img)
    w, h = float(img.width), float(img.height)
    cx, cy = w * 0.5, h * 0.5
    focal = 1.65 * max(w, h)

    rot_z = math.radians(st)
    rot_y = math.radians(hz)
    rot_x = math.radians(vt)

    src_corners = [(0.0, 0.0), (w, 0.0), (w, h), (0.0, h)]
    dst_quad = [
        _project_point_3d(x, y, cx, cy, focal, rot_z, rot_y, rot_x)
        for (x, y) in src_corners
    ]

    scale = compute_inscribed_scale(w, h, dst_quad)
    out_w = max(16, int(round(w * scale)))
    out_h = max(16, int(round(h * scale)))

    # Shift dst_quad into the cropped output coordinate system [0..out_w, 0..out_h]
    crop_x0 = cx - 0.5 * out_w
    crop_y0 = cy - 0.5 * out_h
    shifted_dst = [(qx - crop_x0, qy - crop_y0) for (qx, qy) in dst_quad]

    coeffs = _perspective_coeffs(shifted_dst, src_corners)
    work = img if img.mode in ("RGB", "RGBA") else img.convert("RGBA" if "A" in img.getbands() else "RGB")
    warped = work.transform(
        (out_w, out_h),
        Image.Transform.PERSPECTIVE,
        coeffs,
        resample=Image.Resampling.BICUBIC,
    )
    return cap_edit_dimensions(warped)


def apply_gaussian_blur(
    img: Image.Image,
    *,
    strokes: list[dict[str, Any]] | None = None,
    rects: list[dict[str, Any]] | None = None,
) -> Image.Image:
    """Apply real Gaussian blur for brush strokes and rectangular blur regions."""
    stroke_list = strokes or []
    rect_list = rects or []
    if not stroke_list and not rect_list:
        return img
    if len(stroke_list) > MAX_BLUR_STROKES:
        raise ValueError(f"블러 스트로크는 최대 {MAX_BLUR_STROKES}개까지 가능합니다.")
    if len(rect_list) > MAX_BLUR_RECTS:
        raise ValueError(f"블러 사각형은 최대 {MAX_BLUR_RECTS}개까지 가능합니다.")

    img = cap_edit_dimensions(img)
    base = img.convert("RGBA") if "A" in img.getbands() else img.convert("RGB")
    w, h = base.width, base.height
    min_dim = float(min(w, h))
    # Match live preview blur radius relative to a 720px reference viewport
    sigma_scale = min_dim / 720.0

    # 1. Apply rectangular Gaussian blur regions (fast padded crop blur)
    for rect in rect_list:
        rx = _check_finite(rect.get("x", 0.0), "blur.rect.x", 0.0, 0.995)
        ry = _check_finite(rect.get("y", 0.0), "blur.rect.y", 0.0, 0.995)
        rw = _check_finite(rect.get("w", 0.0), "blur.rect.w", 0.005, 1.0)
        rh = _check_finite(rect.get("h", 0.0), "blur.rect.h", 0.005, 1.0)
        if rx + rw > 1.001 or ry + rh > 1.001:
            raise ValueError("블러 사각형 영역이 이미지 범위를 벗어났습니다.")
        strength = _check_finite(rect.get("strength", 16.0), "blur.rect.strength", 1.0, 60.0)
        sigma = max(1.0, min(60.0, strength * sigma_scale))

        x0 = max(0, min(w - 1, int(round(rx * w))))
        y0 = max(0, min(h - 1, int(round(ry * h))))
        x1 = max(x0 + 1, min(w, int(round((rx + rw) * w))))
        y1 = max(y0 + 1, min(h, int(round((ry + rh) * h))))

        pad = int(math.ceil(sigma * 3.0))
        px0, py0 = max(0, x0 - pad), max(0, y0 - pad)
        px1, py1 = min(w, x1 + pad), min(h, y1 + pad)
        patch = base.crop((px0, py0, px1, py1)).filter(ImageFilter.GaussianBlur(radius=sigma))
        inner = patch.crop((x0 - px0, y0 - py0, x1 - px0, y1 - py0))
        base.paste(inner, (x0, y0))

    # 2. Apply brush strokes grouped by quantized strength for speed & clean blending
    if stroke_list:
        grouped: dict[float, list[dict[str, Any]]] = {}
        for st in stroke_list:
            pts = st.get("points") or []
            if not isinstance(pts, list) or len(pts) < 1 or len(pts) > MAX_STROKE_POINTS:
                raise ValueError("블러 브러시 좌표가 올바르지 않습니다.")
            strength = _check_finite(st.get("strength", 16.0), "blur.stroke.strength", 1.0, 60.0)
            q_strength = round(strength * 2.0) / 2.0
            grouped.setdefault(q_strength, []).append(st)

        for q_strength, group in grouped.items():
            sigma = max(1.0, min(60.0, q_strength * sigma_scale))
            mask = Image.new("L", (w, h), 0)
            draw = ImageDraw.Draw(mask)
            max_r_px = 1.0
            for st in group:
                radius_norm = _check_finite(st.get("radius", 0.04), "blur.stroke.radius", 0.002, 0.25)
                r_px = max(2.0, radius_norm * min_dim)
                max_r_px = max(max_r_px, r_px)
                raw_pts = st["points"]
                xy_pts: list[tuple[float, float]] = []
                for pt in raw_pts:
                    if not isinstance(pt, (list, tuple)) or len(pt) != 2:
                        raise ValueError("블러 브러시 좌표 형식이 올바르지 않습니다.")
                    px = _check_finite(pt[0], "blur.stroke.x", -0.1, 1.1) * w
                    py = _check_finite(pt[1], "blur.stroke.y", -0.1, 1.1) * h
                    xy_pts.append((px, py))
                diam = max(2, int(round(r_px * 2.0)))
                for px, py in xy_pts:
                    draw.ellipse((px - r_px, py - r_px, px + r_px, py + r_px), fill=255)
                if len(xy_pts) >= 2:
                    draw.line(xy_pts, fill=255, width=diam, joint="curve")
            feather = max(1.0, min(8.0, max_r_px * 0.12))
            mask = mask.filter(ImageFilter.GaussianBlur(radius=feather))
            blurred = base.filter(ImageFilter.GaussianBlur(radius=sigma))
            base = Image.composite(blurred, base, mask)

    return base

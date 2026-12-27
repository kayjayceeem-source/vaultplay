"""Gaussian blur and iOS-style perspective/tilt transforms for KeepPlay Photo FullQuickEdit."""

from __future__ import annotations

import math
from typing import Any

from PIL import Image, ImageDraw, ImageFilter

# Safety limits (v1.2.1 lesson): cap both max edge and max total pixels for
# intermediate working buffers (e.g. preview-sized masks). Saved output keeps
# the original resolution; only the 80MP upload ceiling (photo_edit) bounds it.
MAX_EDIT_EDGE = 3840
MAX_EDIT_PIXELS = 3840 * 2160

# Blur strengths (1..60) are quantized into at most this many buckets so the
# number of Gaussian passes is bounded regardless of distinct input strengths.
BLUR_STRENGTH_BUCKETS = 8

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
    # bool is a subclass of int in Python; True would silently become 1.0.
    if isinstance(val, bool):
        raise ValueError(f"{name} 값에는 불리언을 사용할 수 없습니다.")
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
    lo, hi = 0.0, 1.0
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
    return max(1e-6, lo * 0.996)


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

    # Keep the source resolution: the output is an inscribed crop, never larger.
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
    # Never force a minimum size: a 16px floor made tiny/thin images include
    # black pixels outside the warped quad. Clamp to [1, source edge].
    out_w = max(1, min(int(img.width), int(round(w * scale))))
    out_h = max(1, min(int(img.height), int(round(h * scale))))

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
    return warped


def blur_strength_bucket(strength: float) -> int:
    """Map a blur strength in [1, 60] to one of BLUR_STRENGTH_BUCKETS buckets."""
    span = 59.0 / float(BLUR_STRENGTH_BUCKETS - 1)
    idx = int(round((strength - 1.0) / span))
    return max(0, min(BLUR_STRENGTH_BUCKETS - 1, idx))


def _bucket_strength(idx: int) -> float:
    span = 59.0 / float(BLUR_STRENGTH_BUCKETS - 1)
    return 1.0 + idx * span


def _parse_stroke(st: dict[str, Any], w: int, h: int, min_dim: float) -> dict[str, Any]:
    pts = st.get("points") or []
    if not isinstance(pts, list) or len(pts) < 1 or len(pts) > MAX_STROKE_POINTS:
        raise ValueError("블러 브러시 좌표가 올바르지 않습니다.")
    strength = _check_finite(st.get("strength", 16.0), "blur.stroke.strength", 1.0, 60.0)
    radius_norm = _check_finite(st.get("radius", 0.04), "blur.stroke.radius", 0.002, 0.25)
    xy: list[tuple[float, float]] = []
    for pt in pts:
        if not isinstance(pt, (list, tuple)) or len(pt) != 2:
            raise ValueError("블러 브러시 좌표 형식이 올바르지 않습니다.")
        px = _check_finite(pt[0], "blur.stroke.x", -0.1, 1.1) * w
        py = _check_finite(pt[1], "blur.stroke.y", -0.1, 1.1) * h
        xy.append((px, py))
    return {
        "kind": "stroke",
        "points": xy,
        "radius": max(2.0, radius_norm * min_dim),
        "bucket": blur_strength_bucket(strength),
    }


def _parse_rect(rect: dict[str, Any], w: int, h: int) -> dict[str, Any]:
    strength = _check_finite(rect.get("strength", 16.0), "blur.rect.strength", 1.0, 60.0)
    quad = rect.get("quad")
    if quad is not None:
        # Quad corners are source-image normalized coordinates (screen-aligned
        # rectangles drawn while rotated/flipped/tilted become source quads).
        if not isinstance(quad, (list, tuple)) or len(quad) != 4:
            raise ValueError("블러 사각형 꼭짓점은 4개여야 합니다.")
        pts: list[tuple[float, float]] = []
        for pt in quad:
            if not isinstance(pt, (list, tuple)) or len(pt) != 2:
                raise ValueError("블러 사각형 좌표 형식이 올바르지 않습니다.")
            qx = _check_finite(pt[0], "blur.rect.quad.x", -0.1, 1.1) * w
            qy = _check_finite(pt[1], "blur.rect.quad.y", -0.1, 1.1) * h
            pts.append((qx, qy))
        return {"kind": "poly", "points": pts, "bucket": blur_strength_bucket(strength)}

    rx = _check_finite(rect.get("x", 0.0), "blur.rect.x", 0.0, 0.995)
    ry = _check_finite(rect.get("y", 0.0), "blur.rect.y", 0.0, 0.995)
    rw = _check_finite(rect.get("w", 0.0), "blur.rect.w", 0.005, 1.0)
    rh = _check_finite(rect.get("h", 0.0), "blur.rect.h", 0.005, 1.0)
    if rx + rw > 1.001 or ry + rh > 1.001:
        raise ValueError("블러 사각형 영역이 이미지 범위를 벗어났습니다.")
    x0 = max(0, min(w - 1, int(round(rx * w))))
    y0 = max(0, min(h - 1, int(round(ry * h))))
    x1 = max(x0 + 1, min(w, int(round((rx + rw) * w))))
    y1 = max(y0 + 1, min(h, int(round((ry + rh) * h))))
    return {"kind": "rect", "box": (x0, y0, x1, y1), "bucket": blur_strength_bucket(strength)}


def _shape_bounds(shape: dict[str, Any]) -> tuple[float, float, float, float]:
    if shape["kind"] == "rect":
        x0, y0, x1, y1 = shape["box"]
        return (x0, y0, x1, y1)
    xs = [p[0] for p in shape["points"]]
    ys = [p[1] for p in shape["points"]]
    pad = shape["radius"] if shape["kind"] == "stroke" else 0.0
    return (min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad)


def _simplify_polyline(pts: list[tuple[float, float]], tol: float) -> list[tuple[float, float]]:
    """Drop points closer than `tol` px to the previous kept point (keeps both ends).

    Dense brush input (up to 1000 points per stroke) otherwise makes Pillow's
    joint="curve" polyline very slow; skipped points lie within tol of a kept one.
    """
    if len(pts) < 3:
        return pts
    out = [pts[0]]
    tol2 = tol * tol
    for px, py in pts[1:-1]:
        lx, ly = out[-1]
        if (px - lx) ** 2 + (py - ly) ** 2 >= tol2:
            out.append((px, py))
    out.append(pts[-1])
    return out


def _fast_gaussian(img: Image.Image, sigma: float) -> Image.Image:
    """Gaussian blur; large ROIs with large sigma are blurred at reduced scale.

    Downscale factor keeps sigma/f >= 1.5 so the result matches full-res blur
    closely (measured mean abs diff < 0.5/255 on noise).
    """
    w, h = img.size
    factor = 1
    if w * h >= 1_000_000:
        for f in (4, 3, 2):
            if sigma / f >= 1.5 and w // f >= 8 and h // f >= 8:
                factor = f
                break
    if factor == 1:
        return img.filter(ImageFilter.GaussianBlur(radius=sigma))
    small = img.reduce(factor)
    blurred = small.filter(ImageFilter.GaussianBlur(radius=sigma / factor))
    return blurred.resize((w, h), Image.Resampling.BILINEAR)


def _draw_bucket_mask(shapes: list[dict[str, Any]], size: tuple[int, int], origin: tuple[int, int]) -> tuple[Image.Image, float]:
    """Rasterize one strength bucket's shapes into an L mask cropped to `size` at `origin`."""
    mask = Image.new("L", size, 0)
    draw = ImageDraw.Draw(mask)
    ox, oy = origin
    max_r_px = 1.0
    has_stroke = False
    for shape in shapes:
        if shape["kind"] == "rect":
            x0, y0, x1, y1 = shape["box"]
            draw.rectangle((x0 - ox, y0 - oy, x1 - ox - 1, y1 - oy - 1), fill=255)
        elif shape["kind"] == "poly":
            draw.polygon([(x - ox, y - oy) for x, y in shape["points"]], fill=255)
        else:
            has_stroke = True
            r_px = shape["radius"]
            max_r_px = max(max_r_px, r_px)
            pts = [(x - ox, y - oy) for x, y in shape["points"]]
            pts = _simplify_polyline(pts, max(1.0, r_px * 0.2))
            for px, py in pts:
                draw.ellipse((px - r_px, py - r_px, px + r_px, py + r_px), fill=255)
            if len(pts) >= 2:
                draw.line(pts, fill=255, width=max(2, int(round(r_px * 2.0))), joint="curve")
    if has_stroke:
        feather = max(1.0, min(8.0, max_r_px * 0.12))
        mask = mask.filter(ImageFilter.GaussianBlur(radius=feather))
    return mask, max_r_px


def apply_gaussian_blur(
    img: Image.Image,
    *,
    strokes: list[dict[str, Any]] | None = None,
    rects: list[dict[str, Any]] | None = None,
) -> Image.Image:
    """Apply real Gaussian blur for brush strokes and rectangular/quad blur regions.

    Shapes are grouped into a few strength buckets; each bucket is blurred once
    on the tight ROI (union bounds + 3*sigma padding) and composited back.
    Coordinates are normalized to the image passed in (source space).
    """
    stroke_list = strokes or []
    rect_list = rects or []
    if not stroke_list and not rect_list:
        return img
    if len(stroke_list) > MAX_BLUR_STROKES:
        raise ValueError(f"블러 스트로크는 최대 {MAX_BLUR_STROKES}개까지 가능합니다.")
    if len(rect_list) > MAX_BLUR_RECTS:
        raise ValueError(f"블러 사각형은 최대 {MAX_BLUR_RECTS}개까지 가능합니다.")

    base = img.convert("RGBA") if "A" in img.getbands() else img.convert("RGB")
    w, h = base.width, base.height
    min_dim = float(min(w, h))
    # Match live preview blur radius relative to a 720px reference viewport
    sigma_scale = min_dim / 720.0

    buckets: dict[int, list[dict[str, Any]]] = {}
    for rect in rect_list:
        shape = _parse_rect(rect, w, h)
        buckets.setdefault(shape["bucket"], []).append(shape)
    for st in stroke_list:
        shape = _parse_stroke(st, w, h, min_dim)
        buckets.setdefault(shape["bucket"], []).append(shape)

    for bucket in sorted(buckets):
        shapes = buckets[bucket]
        sigma = max(1.0, min(60.0, _bucket_strength(bucket) * sigma_scale))
        bounds = [_shape_bounds(s) for s in shapes]
        feather_pad = 8.0
        pad = int(math.ceil(sigma * 3.0 + feather_pad))
        ux0 = min(b[0] for b in bounds)
        uy0 = min(b[1] for b in bounds)
        ux1 = max(b[2] for b in bounds)
        uy1 = max(b[3] for b in bounds)
        # Region whose pixels can change (shape bounds), clipped to image.
        cx0 = max(0, int(math.floor(ux0)))
        cy0 = max(0, int(math.floor(uy0)))
        cx1 = min(w, int(math.ceil(ux1)) + 1)
        cy1 = min(h, int(math.ceil(uy1)) + 1)
        if cx1 <= cx0 or cy1 <= cy0:
            continue
        # ROI includes padding so the Gaussian sees real neighbouring pixels.
        rx0, ry0 = max(0, cx0 - pad), max(0, cy0 - pad)
        rx1, ry1 = min(w, cx1 + pad), min(h, cy1 + pad)

        roi = base.crop((rx0, ry0, rx1, ry1))
        blurred = _fast_gaussian(roi, sigma)
        mask, _ = _draw_bucket_mask(shapes, (rx1 - rx0, ry1 - ry0), (rx0, ry0))
        merged = Image.composite(blurred, roi, mask)
        base.paste(merged, (rx0, ry0))

    return base

"""KeepPlay v1.2.2 backlog: B1 rotate/flip preview order, B2 perspective focal + vertical sign, quad string rejection, tilt frame floor."""

from __future__ import annotations

import io
import math
import re
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from app.photo_transforms import _project_point_3d, apply_perspective_tilt
from tests.conftest import login_client
from tests.test_v122_review_fixes import _download, _upload

STATIC = Path(__file__).resolve().parents[1] / "app" / "static"

# Asymmetric 4-quadrant image with a fine checker texture so blur is measurable.
QUAD = {"TL": (230, 20, 20), "TR": (20, 190, 30), "BL": (30, 50, 220), "BR": (235, 215, 20)}
COMBOS = [(90, True, False), (90, False, True), (270, True, False), (270, False, True)]


def quadrant_png(w: int = 1200, h: int = 800, textured: bool = False) -> bytes:
    img = Image.new("RGB", (w, h))
    draw = ImageDraw.Draw(img)
    half_w, half_h = w // 2, h // 2
    boxes = {"TL": (0, 0, half_w, half_h), "TR": (half_w, 0, w, half_h), "BL": (0, half_h, half_w, h), "BR": (half_w, half_h, w, h)}
    for key, box in boxes.items():
        draw.rectangle((box[0], box[1], box[2] - 1, box[3] - 1), fill=QUAD[key])
    if textured:
        cell = 6
        for y in range(0, h, cell):
            for x in range(0, w, cell):
                if ((x // cell) + (y // cell)) % 2 == 0:
                    draw.rectangle((x, y, x + cell - 1, y + cell - 1), fill=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def classify(px) -> str:
    """Hue-based quadrant key; tolerates the darkened crop preview and white checker texture."""
    r, g, b = px[:3]
    hi = max(r, g, b)
    if hi < 40:
        return "?"
    if r > 140 and g > 140 and b > 140:
        return "W"
    if r >= 0.8 * hi and g >= 0.7 * hi and b < 0.45 * hi:
        return "BR"
    if r >= 0.8 * hi and g < 0.45 * hi and b < 0.45 * hi:
        return "TL"
    if g >= 0.8 * hi and r < 0.5 * hi and b < 0.6 * hi:
        return "TR"
    if b >= 0.8 * hi and r < 0.5 * hi:
        return "BL"
    return "?"


def corner_labels(img: Image.Image, inset: float = 0.12) -> str:
    """Quadrant key sampled near each corner, order TL, TR, BL, BR."""
    rgb = img.convert("RGB")
    w, h = rgb.size
    pts = [(inset, inset), (1 - inset, inset), (inset, 1 - inset), (1 - inset, 1 - inset)]
    return ",".join(classify(rgb.getpixel((min(w - 1, int(x * w)), min(h - 1, int(y * h))))) for x, y in pts)


def expected_corners(rotate: int, flip_h: bool, flip_v: bool) -> str:
    """Apply server order rotate(CW) -> flip_h -> flip_v to the quadrant layout."""
    grid = [["TL", "TR"], ["BL", "BR"]]
    for _ in range((rotate // 90) % 4):
        grid = [[grid[1][0], grid[0][0]], [grid[1][1], grid[0][1]]]  # clockwise
    if flip_h:
        grid = [row[::-1] for row in grid]
    if flip_v:
        grid = grid[::-1]
    return ",".join([grid[0][0], grid[0][1], grid[1][0], grid[1][1]])


def edit(client, csrf, media_id, payload) -> Image.Image:
    resp = client.post(
        f"/api/v1/media/{media_id}/edit-photo",
        json={**payload, "save_mode": "copy"},
        headers={"x-csrf-token": csrf},
    )
    assert resp.status_code == 200, resp.text
    return _download(client, resp.json()["id"])


# ------------------------------------------------------------------ B1 backend


def test_b1_expected_corner_model_is_asymmetric() -> None:
    # The four failing combos must differ from their 180-degree rotation.
    for rot, fh, fv in COMBOS:
        mine = expected_corners(rot, fh, fv)
        flipped = ",".join(mine.split(",")[::-1])
        assert mine != flipped


@pytest.mark.parametrize("rot,fh,fv", COMBOS)
@pytest.mark.parametrize("crop", [None, {"x": 0.0, "y": 0.0, "w": 0.5, "h": 0.5}])
def test_b1_server_rotate_then_flip_orientation_and_crop(vp_env, rot, fh, fv, crop) -> None:
    client = vp_env["client"]
    csrf = login_client(client)
    item = _upload(client, csrf, quadrant_png(), "quad.png")
    payload = {"rotate": rot, "flip_h": fh, "flip_v": fv}
    full = edit(client, csrf, item["id"], payload)
    assert corner_labels(full) == expected_corners(rot, fh, fv)
    if crop:
        cropped = edit(client, csrf, item["id"], {**payload, "crop": crop})
        # Top-left crop keeps the transformed image's top-left quadrant colour.
        want = expected_corners(rot, fh, fv).split(",")[0]
        assert corner_labels(cropped, inset=0.2) == ",".join([want] * 4)
        assert cropped.size == (full.width // 2, full.height // 2)


def _texture_contrast(img: Image.Image) -> float:
    g = img.convert("L")
    px = list(g.getdata())
    mean = sum(px) / len(px)
    return math.sqrt(sum((p - mean) ** 2 for p in px) / len(px))


@pytest.mark.parametrize("rot,fh,fv", COMBOS)
def test_b1_server_blur_follows_source_pixels_under_rotate_flip(vp_env, rot, fh, fv) -> None:
    """Blur the source TL quadrant; it must land in the corner predicted by rotate -> flip."""
    client = vp_env["client"]
    csrf = login_client(client)
    item = _upload(client, csrf, quadrant_png(textured=True), "quad_tex.png")
    payload = {"rotate": rot, "flip_h": fh, "flip_v": fv}
    saved = edit(
        client, csrf, item["id"],
        {**payload, "blur": {"rects": [{"x": 0.05, "y": 0.05, "w": 0.4, "h": 0.4, "strength": 40}]}},
    ).convert("RGB")
    labels = expected_corners(rot, fh, fv).split(",")
    where = labels.index("TL")  # corner holding the source TL quadrant after the transform
    w, h = saved.size
    contrasts = []
    for i, (fx, fy) in enumerate([(0.25, 0.25), (0.75, 0.25), (0.25, 0.75), (0.75, 0.75)]):
        patch = saved.crop((int((fx - 0.1) * w), int((fy - 0.1) * h), int((fx + 0.1) * w), int((fy + 0.1) * h)))
        contrasts.append(_texture_contrast(patch))
    assert contrasts[where] < 0.5 * min(c for i, c in enumerate(contrasts) if i != where), (contrasts, where)


# ------------------------------------------------------------------ Info 1


@pytest.mark.parametrize("bad", ["5", "0.5", None, True])
def test_info_quad_requires_json_numbers(vp_env, bad) -> None:
    client = vp_env["client"]
    csrf = login_client(client)
    item = _upload(client, csrf, quadrant_png(300, 200), "q.png")
    quad = [[0.1, 0.1], [bad, 0.1], [0.5, 0.5], [0.1, 0.5]]
    resp = client.post(
        f"/api/v1/media/{item['id']}/edit-photo",
        json={"blur": {"rects": [{"quad": quad, "strength": 10}]}, "save_mode": "copy"},
        headers={"x-csrf-token": csrf},
    )
    assert resp.status_code == 422, resp.text


def test_info_quad_numeric_still_accepted(vp_env) -> None:
    client = vp_env["client"]
    csrf = login_client(client)
    item = _upload(client, csrf, quadrant_png(300, 200), "q.png")
    quad = [[0.1, 0.1], [0.5, 0.1], [0.5, 0.5], [0.1, 0.5]]
    resp = client.post(
        f"/api/v1/media/{item['id']}/edit-photo",
        json={"blur": {"rects": [{"quad": quad, "strength": 10}]}, "save_mode": "copy"},
        headers={"x-csrf-token": csrf},
    )
    assert resp.status_code == 200, resp.text


# ------------------------------------------------------------------ Info 2 + B1/B2 source contracts


def test_info_frontend_tilt_frame_has_no_005_floor() -> None:
    src = (STATIC / "editor-photo.js").read_text(encoding="utf-8")
    body = src.split("function computeInscribedScale", 1)[1].split("\n  }", 1)[0]
    assert "0.05" not in body
    assert "Math.max(1e-6" in body


def test_b1_preview_css_writes_flip_before_rotate() -> None:
    src = (STATIC / "quicklook.js").read_text(encoding="utf-8")
    body = src.split("function buildPhotoEditTransform", 1)[1].split("\n    }", 1)[0]
    assert body.index("photoEditState.flipH ? -1") < body.index("photoEditState.rotate % 360) parts.push")


def test_b2_preview_perspective_matches_server_formula_and_vertical_sign() -> None:
    src = (STATIC / "quicklook.js").read_text(encoding="utf-8")
    body = src.split("function buildPhotoEditTransform", 1)[1].split("\n    }", 1)[0]
    assert "perspective(1100px)" not in body
    assert "1.65 * Math.max(lw, lh)" in body
    assert 'rotateX(" + Number(t.vertical).toFixed(2)' in body


def test_b2_server_projection_reference_is_stable() -> None:
    w, h = 1200.0, 800.0
    focal = 1.65 * max(w, h)
    quad = [
        _project_point_3d(x, y, w / 2, h / 2, focal, 0.0, 0.0, math.radians(25))
        for x, y in [(0, 0), (w, 0), (w, h), (0, h)]
    ]
    # vertical +25 narrows the TOP edge on the server.
    top = quad[1][0] - quad[0][0]
    bottom = quad[2][0] - quad[3][0]
    assert top < bottom
    out = apply_perspective_tilt(Image.new("RGB", (1200, 800)), vertical=25)
    assert out.width < 1200 and out.height < 800

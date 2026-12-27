"""KeepPlay v1.2.2 review fixes: H1 blur coordinate space, M1 partial grid scroll, M2 resolution, L1 tiny tilt, L2 blur speed, I1 bool rejection, I3 private hosts."""

from __future__ import annotations

import base64
import io
import random
import time

import pytest
from PIL import Image, ImageDraw

from app.photo_transforms import apply_gaussian_blur, apply_perspective_tilt
from tests.conftest import login_client
from tests.test_v122_photo_edit_smart_paste import _free_port, v122_page  # noqa: F401  (fixture reuse)

MARKER = (255, 0, 0)


def _marker_photo(w: int = 1200, h: int = 800) -> tuple[bytes, tuple[float, float, float, float]]:
    """Striped photo with one solid red marker; returns PNG bytes and marker box (normalized)."""
    img = Image.new("RGB", (w, h), (235, 235, 235))
    draw = ImageDraw.Draw(img)
    for x in range(0, w, 24):
        draw.rectangle((x, 0, x + 10, h), fill=(40, 40, 40))
    box = (0.22, 0.30, 0.34, 0.44)
    # Red/white checker marker: a solid red block would stay red even when blurred.
    mx0, my0, mx1, my1 = int(box[0] * w), int(box[1] * h), int(box[2] * w), int(box[3] * h)
    draw.rectangle((mx0, my0, mx1, my1), fill=(255, 255, 255))
    cell = 8
    for cy in range(my0, my1, cell):
        for cx in range(mx0, mx1, cell):
            if ((cx - mx0) // cell + (cy - my0) // cell) % 2 == 0:
                draw.rectangle((cx, cy, min(cx + cell, mx1) - 1, min(cy + cell, my1) - 1), fill=MARKER)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue(), box


def _red_pixels(img: Image.Image) -> int:
    rgb = img.convert("RGB")
    return sum(1 for r, g, b in rgb.getdata() if r > 200 and g < 60 and b < 60)


def _upload(client, csrf: str, raw: bytes, name: str) -> dict:
    resp = client.post(
        "/api/v1/media/upload",
        files={"file": (name, raw, "image/png")},
        headers={"x-csrf-token": csrf},
    )
    assert resp.status_code in (200, 201), resp.text
    return resp.json()["item"]


def _download(client, media_id: str) -> Image.Image:
    resp = client.get(f"/api/media/{media_id}/download")
    assert resp.status_code == 200, resp.text
    return Image.open(io.BytesIO(resp.content))


# ------------------------------------------------------------------ H1 backend


@pytest.mark.parametrize(
    "transform",
    [
        {"rotate": 90},
        {"rotate": 180},
        {"rotate": 270},
        {"flip_h": True},
        {"flip_v": True},
        {"tilt": {"straighten": 20}},
        {"rotate": 90, "flip_h": True, "tilt": {"straighten": 20, "horizontal": 10}},
        {"rotate": 270, "flip_v": True, "tilt": {"straighten": -15, "vertical": 12}, "crop": {"x": 0.05, "y": 0.05, "w": 0.9, "h": 0.9}},
    ],
)
def test_h1_blur_in_source_space_survives_transforms(vp_env, transform) -> None:
    client = vp_env["client"]
    csrf = login_client(client)
    raw, (x0, y0, x1, y1) = _marker_photo()
    item = _upload(client, csrf, raw, "marker.png")
    marker_px = int((x1 - x0) * 1200) * int((y1 - y0) * 800)

    # Control: same transform without blur keeps the marker fully red.
    ctrl = client.post(
        f"/api/v1/media/{item['id']}/edit-photo",
        json={**transform, "save_mode": "copy"},
        headers={"x-csrf-token": csrf},
    )
    assert ctrl.status_code == 200, ctrl.text
    ctrl_red = _red_pixels(_download(client, ctrl.json()["id"]))
    assert ctrl_red > marker_px * 0.25, (ctrl_red, marker_px)

    pad = 0.03
    payload = {
        **transform,
        "blur": {"rects": [{"x": x0 - pad, "y": y0 - pad, "w": (x1 - x0) + 2 * pad, "h": (y1 - y0) + 2 * pad, "strength": 30}]},
        "save_mode": "copy",
    }
    resp = client.post(
        f"/api/v1/media/{item['id']}/edit-photo",
        json=payload,
        headers={"x-csrf-token": csrf},
    )
    assert resp.status_code == 200, resp.text
    saved = _download(client, resp.json()["id"])
    saved_red = _red_pixels(saved)
    assert saved_red < ctrl_red * 0.05, (saved_red, ctrl_red)


# ------------------------------------------------------------------ M2 / L1


def test_m2_high_res_photo_keeps_resolution_with_blur_and_tilt(vp_env) -> None:
    client = vp_env["client"]
    csrf = login_client(client)
    big = Image.new("RGB", (6000, 4000), (120, 140, 160))
    ImageDraw.Draw(big).rectangle((1000, 1000, 2000, 2000), fill=(250, 250, 10))
    buf = io.BytesIO()
    big.save(buf, format="JPEG", quality=85)
    item = _upload_jpeg(client, csrf, buf.getvalue())

    r_blur = client.post(
        f"/api/v1/media/{item['id']}/edit-photo",
        json={"blur": {"rects": [{"x": 0.1, "y": 0.1, "w": 0.02, "h": 0.02, "strength": 16}]}, "save_mode": "copy"},
        headers={"x-csrf-token": csrf},
    )
    assert r_blur.status_code == 200, r_blur.text
    assert (r_blur.json()["width"], r_blur.json()["height"]) == (6000, 4000)

    r_tilt = client.post(
        f"/api/v1/media/{item['id']}/edit-photo",
        json={"tilt": {"straighten": 1.0}, "save_mode": "copy"},
        headers={"x-csrf-token": csrf},
    )
    assert r_tilt.status_code == 200, r_tilt.text
    tw, th = r_tilt.json()["width"], r_tilt.json()["height"]
    assert tw > 5600 and th > 3700, (tw, th)
    assert tw <= 6000 and th <= 4000


def _upload_jpeg(client, csrf: str, raw: bytes) -> dict:
    resp = client.post(
        "/api/v1/media/upload",
        files={"file": ("big.jpg", raw, "image/jpeg")},
        headers={"x-csrf-token": csrf},
    )
    assert resp.status_code in (200, 201), resp.text
    return resp.json()["item"]


@pytest.mark.parametrize("size", [(1, 1), (8, 8), (10, 1000)])
def test_l1_tiny_or_thin_tilt_has_no_black_border(size) -> None:
    img = Image.new("RGB", size, (210, 180, 120))
    for straighten in (0.5, 20.0, 45.0):
        out = apply_perspective_tilt(img, straighten=straighten, horizontal=8.0, vertical=-6.0)
        assert 1 <= out.width <= size[0] and 1 <= out.height <= size[1], out.size
        black = sum(1 for px in out.convert("RGB").getdata() if px == (0, 0, 0))
        assert black == 0, (size, straighten, out.size, black)


# ------------------------------------------------------------------ L2


def test_l2_blur_many_strengths_is_fast_and_matches_gaussian() -> None:
    random.seed(7)
    img = Image.effect_noise((3840, 2160), 80).convert("RGB")
    strokes = []
    for i in range(200):
        x = random.random() * 0.9
        y = random.random() * 0.9
        pts = [[min(1.0, x + j * 0.0001), min(1.0, y + j * 0.00005)] for j in range(1000)]
        strokes.append({"points": pts, "radius": 0.02, "strength": 1 + (i % 60) * 0.98})
    rects = [{"x": 0, "y": 0, "w": 1, "h": 1, "strength": 60} for _ in range(100)]
    start = time.perf_counter()
    out = apply_gaussian_blur(img, strokes=strokes, rects=rects)
    elapsed = time.perf_counter() - start
    assert out.size == img.size
    assert elapsed < 3.0, f"blur took {elapsed:.2f}s"

    # Numeric fidelity: a single rect blur equals a direct Gaussian blur inside the rect.
    from PIL import ImageFilter

    src = Image.effect_noise((1600, 1000), 90).convert("RGB")
    blurred = apply_gaussian_blur(src, rects=[{"x": 0.25, "y": 0.25, "w": 0.5, "h": 0.5, "strength": 18}])
    ref = src.filter(ImageFilter.GaussianBlur(radius=18 * (1000 / 720.0)))
    inner = (int(0.25 * 1600) + 40, int(0.25 * 1000) + 40, int(0.75 * 1600) - 40, int(0.75 * 1000) - 40)
    a = list(blurred.crop(inner).convert("L").getdata())
    b = list(ref.crop(inner).convert("L").getdata())
    mean_diff = sum(abs(p - q) for p, q in zip(a, b)) / len(a)
    assert mean_diff < 3.0, mean_diff
    outside = (0, 0, 200, 200)
    assert list(blurred.crop(outside).getdata()) == list(src.crop(outside).getdata())


# ------------------------------------------------------------------ I1


@pytest.mark.parametrize(
    "payload",
    [
        {"tilt": {"straighten": True}},
        {"tilt": {"horizontal": False}},
        {"tilt": {"vertical": True}},
        {"blur": {"strokes": [{"points": [[0.5, 0.5]], "radius": True}]}},
        {"blur": {"strokes": [{"points": [[0.5, 0.5]], "strength": True}]}},
        {"blur": {"strokes": [{"points": [[True, 0.5]]}]}},
        {"blur": {"rects": [{"x": True, "y": 0.2, "w": 0.2, "h": 0.2}]}},
        {"blur": {"rects": [{"quad": [[True, 0.1], [0.3, 0.1], [0.3, 0.3], [0.1, 0.3]]}]}},
        {"crop": {"x": False, "y": 0.1, "w": 0.5, "h": 0.5}},
    ],
)
def test_i1_boolean_numeric_params_rejected(vp_env, payload) -> None:
    client = vp_env["client"]
    csrf = login_client(client)
    raw, _ = _marker_photo(300, 200)
    item = _upload(client, csrf, raw, "bool.png")
    resp = client.post(
        f"/api/v1/media/{item['id']}/edit-photo",
        json=payload,
        headers={"x-csrf-token": csrf},
    )
    assert resp.status_code == 422, (payload, resp.status_code, resp.text)


def test_quad_rect_blurs_polygon_region() -> None:
    src = Image.effect_noise((600, 400), 90).convert("RGB")
    out = apply_gaussian_blur(
        src,
        rects=[{"quad": [[0.3, 0.3], [0.7, 0.35], [0.65, 0.7], [0.32, 0.65]], "strength": 20}],
    )
    assert out.size == src.size
    cx, cy = 300, 200
    assert out.getpixel((cx, cy)) != src.getpixel((cx, cy))
    assert out.getpixel((5, 5)) == src.getpixel((5, 5))


# ------------------------------------------------------------------ I3


def test_i3_smart_paste_rejects_private_hosts() -> None:
    import json
    import subprocess
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    script = """
      global.window = {};
      require(process.argv[1]);
      const f = window.VP_SMART_PASTE.parseSupportedVideoUrl;
      const urls = JSON.parse(process.argv[2]);
      console.log(JSON.stringify(urls.map((u) => f(u))));
    """
    urls = [
        "http://127.0.0.1/a.mp4", "http://localhost/a.mp4", "http://[::1]/a.mp4", "http://0.0.0.0/a.mp4",
        "http://10.0.0.5/a.mp4", "http://192.168.0.2/a.mp4", "http://169.254.1.1/a.mp4",
        "http://172.16.0.1/a.mp4", "http://172.31.255.1/a.mp4",
        "http://172.15.0.1/a.mp4", "https://example.com/a.mp4", "https://youtu.be/abc",
    ]
    proc = subprocess.run(
        ["node", "-e", script, str(root / "app/static/smart-paste.js"), json.dumps(urls)],
        capture_output=True, text=True, check=True,
    )
    got = json.loads(proc.stdout)
    assert got[:9] == [None] * 9, got
    assert all(g is not None for g in got[9:]), got

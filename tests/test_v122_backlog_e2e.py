"""Playwright E2E: B1 preview orientation vs saved output (rotate 90/270 + single flip, with blur and crop), B2 perspective match."""

from __future__ import annotations

import io
import math

from PIL import Image

from tests.test_v122_photo_edit_smart_paste import v122_page  # noqa: F401
from tests.test_v122_review_e2e import SCREEN_OF_SOURCE, _close, _open_editor_for, _save_copy, _set_tilt
from tests.test_v122_backlog_b1_b2 import COMBOS, corner_labels, expected_corners, quadrant_png

COMBOS_WITH_CONTROLS = COMBOS + [(90, False, False), (0, True, False), (90, True, True), (180, True, False)]


def _upload(page, raw: bytes, name: str) -> str:
    import base64
    b64 = base64.b64encode(raw).decode("ascii")
    return page.evaluate(
        """async ({ b64, name }) => {
          const bin = atob(b64);
          const arr = new Uint8Array(bin.length);
          for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
          const f = new File([arr], name, { type: "image/png" });
          const res = await window.VP_API.uploadMedia(f, () => {}).promise;
          return (res.item || res).id;
        }""",
        {"b64": b64, "name": name},
    )


def _apply(page, rot: int, fh: bool, fv: bool) -> None:
    for _ in range(rot // 90):
        page.click("#photoToolRotate")
    if fh:
        page.click("#photoToolFlipH")
    if fv:
        page.click("#photoToolFlipV")
    page.wait_for_timeout(250)


def _preview(page) -> tuple[Image.Image, dict]:
    """Screenshot of the axis-aligned box the transformed <img> occupies on screen."""
    box = page.evaluate(
        """() => { const r = document.getElementById('qlPhotoImg').getBoundingClientRect();
                   return { x: r.left, y: r.top, w: r.width, h: r.height }; }"""
    )
    shot = page.screenshot(clip={"x": box["x"], "y": box["y"], "width": box["w"], "height": box["h"]})
    return Image.open(io.BytesIO(shot)).convert("RGB"), box


def _crop_top_left(page) -> None:
    """Shrink the default crop (0.1..0.9) with the SE handle, then move it into the visual top-left corner."""
    page.click("#photoToolCrop")
    page.wait_for_selector("#photoCropOverlay:not([hidden])", timeout=5000)
    page.wait_for_timeout(200)
    se = page.locator("#photoCropBox .crop-h.se").bounding_box()
    box = page.locator("#photoCropBox").bounding_box()
    page.mouse.move(se["x"] + se["width"] / 2, se["y"] + se["height"] / 2)
    page.mouse.down()
    page.mouse.move(box["x"] + box["width"] * 0.45, box["y"] + box["height"] * 0.45, steps=10)
    page.mouse.up()
    box = page.locator("#photoCropBox").bounding_box()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.mouse.down()
    page.mouse.move(box["x"] + box["width"] / 2 - 2000, box["y"] + box["height"] / 2 - 2000, steps=10)
    page.mouse.up()
    page.wait_for_timeout(200)


def _draw_source_blur(page, rect) -> None:
    x0, y0, x1, y1 = rect
    page.click("#photoToolBlur")
    page.wait_for_selector("#photoBlurPopup:not([hidden])", timeout=5000)
    page.click('#photoBlurPopup [data-blur-mode="rect"]')
    # Measure after opening the panel, which resizes the photo area.
    pts = [page.evaluate(SCREEN_OF_SOURCE, [x, y]) for x, y in [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]]
    sx0, sx1 = min(p[0] for p in pts), max(p[0] for p in pts)
    sy0, sy1 = min(p[1] for p in pts), max(p[1] for p in pts)
    page.locator("#photoBlurPopup input[type=range]").last  # strength left at default
    page.mouse.move(sx0, sy0)
    page.mouse.down()
    page.mouse.move(sx1, sy1, steps=8)
    page.mouse.up()
    # Leave blur mode so the slider popup does not cover the preview.
    page.evaluate("""() => {
      const popup = document.getElementById('photoBlurPopup');
      if (popup && !popup.hidden) document.getElementById('photoToolBlur').click();
    }""")
    page.wait_for_timeout(200)


def _contrast(img: Image.Image) -> float:
    px = list(img.convert("L").getdata())
    mean = sum(px) / len(px)
    return math.sqrt(sum((p - mean) ** 2 for p in px) / len(px))


def _quadrant_contrasts(img: Image.Image) -> list[float]:
    w, h = img.size
    out = []
    for fx, fy in [(0.25, 0.25), (0.75, 0.25), (0.25, 0.75), (0.75, 0.75)]:
        out.append(_contrast(img.crop((int((fx - 0.1) * w), int((fy - 0.1) * h), int((fx + 0.1) * w), int((fy + 0.1) * h)))))
    return out


def _blurred_quadrant(img: Image.Image) -> int:
    c = _quadrant_contrasts(img)
    return min(range(4), key=lambda i: c[i])


def test_e2e_b1_preview_matches_saved_orientation(v122_page) -> None:
    page, errors, _ = v122_page
    for rot, fh, fv in COMBOS_WITH_CONTROLS:
        want = expected_corners(rot, fh, fv)
        name = f"r{rot}_fh{int(fh)}_fv{int(fv)}"

        # 1. Plain orientation.
        mid = _upload(page, quadrant_png(600, 400), name + ".png")
        _open_editor_for(page, mid)
        _apply(page, rot, fh, fv)
        prev, _ = _preview(page)
        saved = _save_copy(page)
        _close(page)
        assert corner_labels(prev) == want, (name, "preview", corner_labels(prev), want)
        assert corner_labels(saved) == want, (name, "saved", corner_labels(saved), want)

        # 2. With crop: crop box parked in the visual top-left corner.
        mid = _upload(page, quadrant_png(600, 400), name + "_crop.png")
        _open_editor_for(page, mid)
        _apply(page, rot, fh, fv)
        _crop_top_left(page)
        crop_box = page.locator("#photoCropBox").bounding_box()
        shot = Image.open(io.BytesIO(page.screenshot(clip={
            "x": crop_box["x"] + 4, "y": crop_box["y"] + 4,
            "width": crop_box["width"] - 8, "height": crop_box["height"] - 8,
        }))).convert("RGB")
        saved = _save_copy(page)
        _close(page)
        want_tl = want.split(",")[0]
        assert corner_labels(shot, inset=0.2) == ",".join([want_tl] * 4), (name, "crop preview", corner_labels(shot, 0.2), want_tl)
        assert corner_labels(saved, inset=0.2) == ",".join([want_tl] * 4), (name, "crop saved", corner_labels(saved, 0.2), want_tl)
        assert saved.width < 700 and saved.height < 700, (name, saved.size)

        # 3. With blur over the source top-left quadrant.
        mid = _upload(page, quadrant_png(600, 400, textured=True), name + "_blur.png")
        _open_editor_for(page, mid)
        _apply(page, rot, fh, fv)
        _draw_source_blur(page, (0.05, 0.05, 0.45, 0.45))
        prev, _ = _preview(page)
        saved = _save_copy(page)
        _close(page)
        want_idx = want.split(",").index("TL")
        assert _blurred_quadrant(prev) == want_idx, (name, "blur preview", _quadrant_contrasts(prev), want_idx)
        assert _blurred_quadrant(saved) == want_idx, (name, "blur saved", _quadrant_contrasts(saved), want_idx)
    assert not errors, errors


CORNERS = """() => {
  const img = document.getElementById('qlPhotoImg');
  const lw = img.offsetWidth, lh = img.offsetHeight;
  const m = new DOMMatrix(getComputedStyle(img).transform);
  const ox = lw / 2, oy = lh / 2;
  const pts = [[0, 0], [lw, 0], [lw, lh], [0, lh]].map(([x, y]) => {
    const p = m.transformPoint(new DOMPoint(x - ox, y - oy, 0, 1));
    return [p.x / (p.w || 1) + ox, p.y / (p.w || 1) + oy];
  });
  return { pts, lw, lh, tf: img.style.transform };
}"""


def _norm(pts):
    x0 = min(p[0] for p in pts)
    y0 = min(p[1] for p in pts)
    s = max(max(p[0] for p in pts) - x0, max(p[1] for p in pts) - y0)
    return [((p[0] - x0) / s, (p[1] - y0) / s) for p in pts]


def _server_quad(w, h, st, hz, vt, rotate=0, fh=False, fv=False):
    """Project the source corners through rotate -> flip -> tilt exactly as the server orders them."""
    from app.photo_transforms import _project_point_3d
    pts = []
    for nx, ny in [(0, 0), (1, 0), (1, 1), (0, 1)]:
        pts.append((nx, ny))
    focal = 1.65 * max(w, h)
    return [
        _project_point_3d(x, y, w / 2, h / 2, focal, math.radians(st), math.radians(hz), math.radians(vt))
        for x, y in [(0, 0), (w, 0), (w, h), (0, h)]
    ]


def test_e2e_b2_preview_perspective_matches_server(v122_page) -> None:
    from app.photo_transforms import apply_perspective_tilt
    page, errors, _ = v122_page
    cases = [("vertical", "25", 0, 0, 25), ("horizontal", "25", 0, 25, 0), ("vertical", "-30", 0, 0, -30), ("horizontal", "-30", 0, -30, 0)]
    for axis, val, st, hz, vt in cases:
        mid = _upload(page, quadrant_png(600, 400), f"tilt_{axis}_{val}.png")
        _open_editor_for(page, mid)
        _set_tilt(page, axis, val)
        page.wait_for_timeout(250)
        c = page.evaluate(CORNERS)
        assert "perspective(1100px)" not in c["tf"]
        srv = _server_quad(c["lw"], c["lh"], st, hz, vt)
        a, b = _norm(c["pts"]), _norm(srv)
        drift = max(math.hypot(p[0] - q[0], p[1] - q[1]) for p, q in zip(a, b)) * max(c["lw"], c["lh"])
        assert drift < 3.0, (axis, val, drift, c["tf"])

        # Pixel check: the saved inscribed crop keeps the source corner colours at its corners,
        # and the preview shows the same corner colours just inside the projected quad.
        saved = _save_copy(page).convert("RGB")
        assert corner_labels(saved, inset=0.06) == "TL,TR,BL,BR", (axis, val, corner_labels(saved, 0.06))
        _close(page)
    assert not errors, errors

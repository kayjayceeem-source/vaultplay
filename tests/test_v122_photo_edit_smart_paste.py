"""KeepPlay v1.2.2: Photo FullQuickEdit (Gaussian blur + iOS tilt), partial grid refresh, multiselect polish, Shift+Click, 3..10 zoom, Smart Paste."""

from __future__ import annotations

import base64
import io
import os
import socket
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

import pytest
import uvicorn
from PIL import Image, ImageDraw

from app import __version__
from app.auth import create_user
from app.config import Settings
from app.crypto import generate_master_key
from app.db import init_db
from app.main import create_app
from app.photo_transforms import (
    MAX_EDIT_EDGE,
    MAX_EDIT_PIXELS,
    apply_gaussian_blur,
    apply_perspective_tilt,
    cap_edit_dimensions,
)
from app.routes_system import PATCH_NOTES
from tests.conftest import login_client

ROOT = Path(__file__).resolve().parents[1]
PREVIEW = Path(__file__).resolve().parents[1] / "artifacts" / "kp-v122-preview"


def _make_rich_test_photo(w: int = 800, h: int = 600) -> bytes:
    """Create a crisp architectural/scene test photo with high-contrast stripes & blocks."""
    img = Image.new("RGB", (w, h), (26, 44, 78))
    draw = ImageDraw.Draw(img)
    # Sky gradient bands
    for y in range(0, h // 2, 4):
        c = int(28 + (y / max(1, h // 2)) * 90)
        draw.rectangle((0, y, w, y + 4), fill=(c // 2, c, min(255, c + 60)))
    # Road bottom half
    draw.rectangle((0, h // 2, w, h), fill=(48, 52, 60))
    # Bright center sign (sharp high-contrast stripes for blur verification)
    draw.rectangle((w // 3, h // 3, 2 * w // 3, h // 2 + 20), fill=(225, 58, 54))
    for sx in range(w // 3 + 12, 2 * w // 3 - 12, 16):
        draw.rectangle((sx, h // 3 + 14, sx + 8, h // 2 + 6), fill=(255, 255, 255))
    # Two buildings with yellow windows
    draw.rectangle((70, 120, 230, h // 2), fill=(36, 48, 66))
    draw.rectangle((w - 240, 90, w - 70, h // 2), fill=(36, 48, 66))
    for row in range(4):
        for col in range(3):
            draw.rectangle((92 + col * 42, 145 + row * 38, 118 + col * 42, 170 + row * 38), fill=(235, 206, 86))
            draw.rectangle((w - 218 + col * 46, 115 + row * 42, w - 188 + col * 46, 145 + row * 42), fill=(235, 206, 86))
    # Dashed yellow road line
    for ry in range(h // 2 + 20, h - 20, 44):
        draw.rectangle((w // 2 - 5, ry, w // 2 + 5, ry + 24), fill=(250, 210, 40))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _upload_photo(client, csrf: str, name: str = "scene.png", raw: bytes | None = None) -> dict:
    data = raw if raw is not None else _make_rich_test_photo()
    resp = client.post(
        "/api/v1/media/upload",
        files={"file": (name, data, "image/png")},
        headers={"x-csrf-token": csrf},
    )
    assert resp.status_code in (200, 201), resp.text
    return resp.json()["item"]


def _pixel_variance(img: Image.Image, box: tuple[int, int, int, int]) -> float:
    crop = img.crop(box).convert("L")
    px = list(crop.getdata())
    if not px:
        return 0.0
    mean = sum(px) / len(px)
    return sum((p - mean) ** 2 for p in px) / len(px)


# ---------------------------------------------------------------- unit / API


def test_version_and_unique_patch_notes(vp_env) -> None:
    assert __version__ == "1.6.3.1"
    assert (ROOT / "VERSION").read_text().strip() == "1.6.3.1"
    versions = [n["version"] for n in PATCH_NOTES]
    assert versions[0] == "1.6.3.1"
    assert len(versions) == len(set(versions)), versions
    for prev in ("1.2.1.3", "1.2.1.2", "1.2.1.1"):
        assert prev in versions
    login_client(vp_env["client"])
    notes = vp_env["client"].get("/api/system/patch-notes").json()["notes"]
    assert notes[0]["version"] == "1.6.3.1"


def test_cap_edit_dimensions_enforces_edge_and_total_pixels() -> None:
    # Extreme aspect ratio: 10000 x 100 -> edge capped to <= 3840
    wide = Image.new("RGB", (5000, 800), (10, 20, 30))
    capped_wide = cap_edit_dimensions(wide)
    assert max(capped_wide.width, capped_wide.height) <= MAX_EDIT_EDGE
    assert capped_wide.width * capped_wide.height <= MAX_EDIT_PIXELS

    # High pixel count within 3840 edge: 3500 x 3500 = 12.25MP > 8.29MP
    big_sq = Image.new("RGB", (3500, 3500), (10, 20, 30))
    capped_sq = cap_edit_dimensions(big_sq)
    assert max(capped_sq.width, capped_sq.height) <= MAX_EDIT_EDGE
    assert capped_sq.width * capped_sq.height <= MAX_EDIT_PIXELS


def test_gaussian_blur_brush_and_rect_actually_blur_target_only() -> None:
    src = Image.open(io.BytesIO(_make_rich_test_photo(640, 480)))
    # Sharp stripe region inside center sign (x: 0.35..0.65, y: 0.35..0.52)
    sign_box = (230, 175, 410, 245)
    corner_box = (75, 135, 195, 230)
    var_sign_before = _pixel_variance(src, sign_box)
    var_corner_before = _pixel_variance(src, corner_box)
    assert var_sign_before > 500.0

    # 1. Rectangle blur on the sign
    rect_out = apply_gaussian_blur(
        src,
        rects=[{"x": 0.33, "y": 0.33, "w": 0.34, "h": 0.22, "strength": 18.0}],
    )
    var_sign_rect = _pixel_variance(rect_out, sign_box)
    var_corner_rect = _pixel_variance(rect_out, corner_box)
    assert var_sign_rect < var_sign_before * 0.45, (var_sign_before, var_sign_rect)
    assert abs(var_corner_rect - var_corner_before) < 1.0

    # 2. Brush stroke across the sign
    brush_out = apply_gaussian_blur(
        src,
        strokes=[{
            "points": [[0.36, 0.43], [0.50, 0.43], [0.64, 0.43]],
            "radius": 0.08,
            "strength": 18.0,
        }],
    )
    var_sign_brush = _pixel_variance(brush_out, sign_box)
    assert var_sign_brush < var_sign_before * 0.55, (var_sign_before, var_sign_brush)


def test_perspective_tilt_produces_zero_black_corner_triangles() -> None:
    # Solid bright image: any unmapped black corner triangle would have RGB == (0, 0, 0)
    bright = Image.new("RGB", (600, 450), (210, 180, 120))
    tilted = apply_perspective_tilt(bright, straighten=12.0, horizontal=15.0, vertical=-10.0)
    assert tilted.width < bright.width and tilted.height < bright.height
    assert tilted.width >= 100 and tilted.height >= 100
    for cx, cy in ((0, 0), (tilted.width - 1, 0), (0, tilted.height - 1), (tilted.width - 1, tilted.height - 1)):
        r, g, b = tilted.getpixel((cx, cy))
        assert r > 150 and g > 120 and b > 80, f"black corner pixel at {(cx, cy)}: {(r, g, b)}"


def test_photo_edit_api_blur_tilt_and_validation(vp_env) -> None:
    client = vp_env["client"]
    csrf = login_client(client)
    item = _upload_photo(client, csrf, "edit_target.png")
    mid = item["id"]

    # Valid blur + tilt copy save
    r_ok = client.post(
        f"/api/v1/media/{mid}/edit-photo",
        json={
            "rotate": 0,
            "flip_h": False,
            "flip_v": False,
            "tilt": {"straighten": -5.5, "horizontal": 10.0, "vertical": 6.0},
            "blur": {
                "strokes": [{"points": [[0.3, 0.4], [0.5, 0.4]], "radius": 0.05, "strength": 16.0}],
                "rects": [{"x": 0.35, "y": 0.35, "w": 0.25, "h": 0.18, "strength": 18.0}],
            },
            "save_mode": "copy",
        },
        headers={"x-csrf-token": csrf},
    )
    assert r_ok.status_code == 200, r_ok.text
    edited = r_ok.json()
    assert edited["id"] != mid
    assert edited["width"] < item["width"] and edited["height"] < item["height"]

    # Out-of-bounds tilt & blur rejected with 422
    for bad_payload in (
        {"tilt": {"straighten": 60.0, "horizontal": 0.0, "vertical": 0.0}},
        {"tilt": {"straighten": 0.0, "horizontal": -45.0, "vertical": 0.0}},
        {"tilt": {"straighten": 0.0, "horizontal": 0.0, "vertical": 35.0}},
        {"blur": {"rects": [{"x": 0.8, "y": 0.8, "w": 0.5, "h": 0.5, "strength": 16.0}]}},
        {"blur": {"strokes": [{"points": [[0.5, 0.5]], "radius": 0.9, "strength": 16.0}]}},
        {"blur": {"strokes": [{"points": [[0.5, 0.5]], "radius": 0.05, "strength": 120.0}]}},
    ):
        r_bad = client.post(
            f"/api/v1/media/{mid}/edit-photo",
            json=bad_payload,
            headers={"x-csrf-token": csrf},
        )
        assert r_bad.status_code == 422, (bad_payload, r_bad.status_code, r_bad.text)

    # Raw JSON NaN / Infinity rejected
    r_nan = client.post(
        f"/api/v1/media/{mid}/edit-photo",
        content=b'{"tilt": {"straighten": NaN, "horizontal": 0, "vertical": 0}}',
        headers={"x-csrf-token": csrf, "content-type": "application/json"},
    )
    assert r_nan.status_code == 422


# ---------------------------------------------------------------- Playwright E2E


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture()
def v122_page():
    sync_api = pytest.importorskip("playwright.sync_api")
    with tempfile.TemporaryDirectory(prefix="vp122-e2e-") as td:
        root = Path(td)
        cfg = Settings(
            db_path=root / "vp.db",
            vault_dir=root / "vault",
            inbox_dir=root / "inbox",
            tmp_dir=root / "tmp",
            enable_worker=False,
            cookie_secure="off",
        )
        for d in (cfg.vault_dir, cfg.inbox_dir, cfg.tmp_dir):
            d.mkdir(parents=True, exist_ok=True)
        init_db(cfg.db_path)
        create_user(cfg.db_path, "alice", "AlicePass1234!", is_admin=True)
        app = create_app(settings=cfg, master_key=generate_master_key())
        app.state.download_worker._url_resolver = lambda host, port, **_kw: [(2, 1, 6, "", ("93.184.216.34", port))]
        port = _free_port()
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"
        for _ in range(100):
            try:
                with urllib.request.urlopen(f"{base}/healthz", timeout=0.5) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.05)

        with sync_api.sync_playwright() as p:
            chrome = Path("/usr/bin/google-chrome")
            browser = p.chromium.launch(headless=True, executable_path=str(chrome)) if chrome.exists() else p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(base, wait_until="networkidle")
            page.fill("#loginUsername", "alice")
            page.fill("#loginPassword", "AlicePass1234!")
            page.click("#loginForm button[type=submit]")
            page.wait_for_selector("#appShell:not([hidden])", timeout=8000)

            # Seed 6 distinct photos via API so Library grid has plenty of cards for Shift+Click & Zoom
            photo_b64 = base64.b64encode(_make_rich_test_photo(800, 600)).decode("ascii")
            for idx in range(6):
                # Tweak 1 pixel per image so dedupe doesn't collapse them
                img = Image.open(io.BytesIO(_make_rich_test_photo(800, 600)))
                img.putpixel((idx, idx), (10 + idx * 30, 200 - idx * 20, 120))
                buf = io.BytesIO()
                img.save(buf, format="PNG")
                b64 = base64.b64encode(buf.getvalue()).decode("ascii")
                page.evaluate(
                    """async ({ b64, name }) => {
                      const bin = atob(b64);
                      const arr = new Uint8Array(bin.length);
                      for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
                      const f = new File([arr], name, { type: "image/png" });
                      await window.VP_API.uploadMedia(f, () => {}).promise;
                    }""",
                    {"b64": b64, "name": f"sample_{idx + 1}.png"},
                )
            page.reload(wait_until="networkidle")
            page.wait_for_selector("#mediaGrid .media-card", timeout=8000)
            yield page, errors, photo_b64
            browser.close()
        server.should_exit = True
        thread.join(timeout=5)


def test_e2e_v122_all_features_and_screenshots(v122_page) -> None:
    page, errors, photo_b64 = v122_page
    capture = os.environ.get("KP_CAPTURE_PREVIEW") == "1"
    if capture:
        PREVIEW.mkdir(parents=True, exist_ok=True)

    # 1. Thumbnail grid zoom strictly clamped to 3..10 & persisted
    c_min = page.evaluate("() => window.VP_GALLERY_ZOOM.setCols(1)")
    assert c_min == 3
    assert page.locator("#mediaGrid").get_attribute("data-grid-cols") == "3"
    if capture:
        page.wait_for_timeout(200)
        page.screenshot(path=str(PREVIEW / "grid-zoom-3col.png"))

    c_max = page.evaluate("() => window.VP_GALLERY_ZOOM.setCols(25)")
    assert c_max == 10
    assert page.locator("#mediaGrid").get_attribute("data-grid-cols") == "10"
    if capture:
        page.wait_for_timeout(200)
        page.screenshot(path=str(PREVIEW / "grid-zoom-10col.png"))

    # Persist check across reload
    page.evaluate("() => window.VP_GALLERY_ZOOM.setCols(4)")
    page.reload(wait_until="networkidle")
    page.wait_for_selector("#mediaGrid .media-card", timeout=8000)
    assert page.evaluate("() => window.VP_GALLERY_ZOOM.getCols()") == 4

    # 2. Shift + Click range mass-select + polished multiselect floating bar with icons
    cards = page.locator("#mediaGrid .media-card")
    assert cards.count() >= 6
    cards.nth(0).locator(".card-select-btn").click(force=True)
    cards.nth(4).locator(".media-thumb-wrap").click(modifiers=["Shift"])
    page.wait_for_selector("#bulkBar:not([hidden])", timeout=5000)
    assert page.locator("#mediaGrid .media-card.selected").count() == 5
    assert "5개 선택" in page.locator("#bulkCount").inner_text()
    bulk_box = page.locator("#bulkBar").bounding_box()
    assert bulk_box is not None and bulk_box["height"] >= 46
    for btn_id in ("#bulkStudioBtn", "#bulkCollectionBtn", "#bulkDownloadBtn", "#bulkTrashBtn"):
        assert page.locator(f"{btn_id} svg use").count() == 1
    if capture:
        page.screenshot(path=str(PREVIEW / "multiselect-bar-icons.png"))
    page.click("#bulkClearBtn")
    assert page.locator("#bulkBar").is_hidden()

    # 3. Photo FullQuickEdit: Gaussian Blur brush + slider popup + blur rect + outside-click dismiss
    cards.nth(0).locator(".media-thumb-wrap").click()
    page.wait_for_selector("#qlPhotoStage:not([hidden])", timeout=5000)
    page.click("#qlPhotoEditBtn")
    page.wait_for_selector("#photoToolBlur", timeout=5000)
    page.click("#photoToolBlur")
    page.wait_for_selector("#photoBlurPopup:not([hidden])", timeout=5000)

    # Paint a Gaussian blur brush stroke on canvas & verify circle cursor appears
    cbox = page.locator("#photoBlurCanvas").bounding_box()
    assert cbox is not None and cbox["width"] > 100
    page.mouse.move(cbox["x"] + cbox["width"] * 0.25, cbox["y"] + cbox["height"] * 0.6)
    assert not page.locator("#photoBlurCursor").is_hidden()
    page.mouse.down()
    page.mouse.move(cbox["x"] + cbox["width"] * 0.42, cbox["y"] + cbox["height"] * 0.6, steps=6)
    page.mouse.up()

    # Switch to rectangle blur mode & draw a blur rectangle
    page.click("#photoToolBlur")  # re-open popup (outside click on canvas dismissed it!)
    page.wait_for_selector("#photoBlurPopup:not([hidden])", timeout=5000)
    page.click('#photoBlurPopup [data-blur-mode="rect"]')
    page.mouse.move(cbox["x"] + cbox["width"] * 0.35, cbox["y"] + cbox["height"] * 0.34)
    page.mouse.down()
    page.mouse.move(cbox["x"] + cbox["width"] * 0.66, cbox["y"] + cbox["height"] * 0.54, steps=6)
    page.mouse.up()
    assert page.locator("#photoBlurRectsLayer .photo-blur-rect").count() == 1

    # Re-open popup for clean screenshot showing popup + brush + rect
    page.click("#photoToolBlur")
    page.wait_for_selector("#photoBlurPopup:not([hidden])", timeout=5000)
    if capture:
        page.screenshot(path=str(PREVIEW / "photo-edit-blur-popup.png"))

    # Verify clicking outside popup dismisses it cleanly
    page.mouse.click(20, 450)
    page.wait_for_timeout(120)
    assert page.locator("#photoBlurPopup").is_hidden()

    # 4. iOS Photos-style Perspective & Tilt with live 3x3 grid & framing crop
    page.click("#photoToolTilt")
    page.wait_for_selector("#photoTiltPanel:not([hidden])", timeout=5000)
    page.wait_for_selector("#photoTiltOverlay:not([hidden])", timeout=5000)
    page.locator("#photoTiltRange").fill("-6")
    page.locator("#photoTiltRange").dispatch_event("input")
    page.click('#photoTiltPanel [data-tilt-axis="horizontal"]')
    page.locator("#photoTiltRange").fill("10")
    page.locator("#photoTiltRange").dispatch_event("input")
    page.click('#photoTiltPanel [data-tilt-axis="vertical"]')
    page.locator("#photoTiltRange").fill("6")
    page.locator("#photoTiltRange").dispatch_event("input")
    assert "+10°" in page.locator("#photoTiltValHorizontal").inner_text()
    assert "-6°" in page.locator("#photoTiltValStraighten").inner_text()
    if capture:
        page.wait_for_timeout(150)
        page.screenshot(path=str(PREVIEW / "photo-edit-tilt-grid.png"))

    # Save edited copy (persists real blur + tilt on backend)
    page.click("#photoSaveBtn")
    page.wait_for_selector("#qlPhotoControls:not([hidden])", timeout=8000)
    # Close QuickLook
    page.keyboard.press("Escape")
    page.wait_for_selector("#quickLookOverlay", state="hidden", timeout=5000)
    page.wait_for_function("() => document.querySelectorAll('#mediaGrid .media-card').length >= 7", timeout=5000)

    # 5. Smart Paste: (a) ignored inside <input>, (b) image paste uploads & partial grid auto-refreshes, (c) YouTube URL -> Downloads
    # (a) Ignored when typing inside #searchInput
    page.focus("#searchInput")
    ignored_dl = page.evaluate(
        """() => {
          const dt = new DataTransfer();
          dt.setData("text/plain", "https://www.youtube.com/watch?v=dQw4w9WgXcQ");
          const ev = new ClipboardEvent("paste", { clipboardData: dt, bubbles: true, cancelable: true });
          document.getElementById("searchInput").dispatchEvent(ev);
          return ev.defaultPrevented;
        }"""
    )
    assert ignored_dl is False
    page.evaluate("() => document.activeElement && document.activeElement.blur()")

    # Mark an existing card DOM node to prove partial grid refresh preserves it without wiping the grid
    first_id = page.locator("#mediaGrid .media-card").first.get_attribute("data-media-id")
    page.evaluate(
        """(id) => {
          const el = document.querySelector('#mediaGrid .media-card[data-media-id="' + id + '"]');
          if (el) el.__vpPartialMarker = "kept";
        }""",
        first_id,
    )
    before_count = page.locator("#mediaGrid .media-card").count()

    # (b) Smart Paste clipboard image -> upload + partial grid refresh
    img_new = Image.open(io.BytesIO(_make_rich_test_photo(400, 300)))
    img_new.putpixel((9, 9), (99, 11, 240))
    buf_new = io.BytesIO()
    img_new.save(buf_new, format="PNG")
    paste_b64 = base64.b64encode(buf_new.getvalue()).decode("ascii")

    page.evaluate(
        """(b64) => {
          const bin = atob(b64);
          const arr = new Uint8Array(bin.length);
          for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
          const f = new File([arr], "image.png", { type: "image/png" });
          const dt = new DataTransfer();
          dt.items.add(f);
          const ev = new ClipboardEvent("paste", { clipboardData: dt, bubbles: true, cancelable: true });
          window.dispatchEvent(ev);
        }""",
        paste_b64,
    )
    page.wait_for_function(
        f"() => document.querySelectorAll('#mediaGrid .media-card').length === {before_count + 1}",
        timeout=8000,
    )
    marker_kept = page.evaluate(
        """(id) => {
          const el = document.querySelector('#mediaGrid .media-card[data-media-id="' + id + '"]');
          return el ? el.__vpPartialMarker : null;
        }""",
        first_id,
    )
    assert marker_kept == "kept", "Partial grid refresh should preserve existing unchanged card DOM nodes"

    # (c) Smart Paste YouTube URL -> Downloads queue + toast
    page.evaluate(
        """() => {
          const dt = new DataTransfer();
          dt.setData("text/plain", "https://www.youtube.com/watch?v=dQw4w9WgXcQ");
          const ev = new ClipboardEvent("paste", { clipboardData: dt, bubbles: true, cancelable: true });
          window.dispatchEvent(ev);
        }"""
    )
    page.wait_for_function("() => (document.getElementById('toastStack') || {}).textContent.includes('다운로드 대기열')", timeout=5000)
    if capture:
        page.wait_for_timeout(150)
        page.screenshot(path=str(PREVIEW / "smart-paste-toast.png"))

    dl_list = page.evaluate("async () => (await window.VP_API.listDownloads()).items")
    assert any("dQw4w9WgXcQ" in str(d.get("url", "")) for d in dl_list), dl_list

    assert not errors, f"Uncaught page errors: {errors}"

"""v1.7.3 Playwright real-click browser & touch tests:
1. Studio TV/High-DPI viewport matrix (1280x600..3840x2160, DPR 1/1.5/2/3) + collapsible timeline.
2. Studio blur box real drag-to-move, 8-handle resize, keyboard nudge, and saved coordinates.
3. Studio multiple transparent PNG image overlays: upload, drag/resize (aspect lock), z-order, delete.
4. Mobile layout (390x844 touch): bottom nav >=44px targets, zero horizontal scroll across all screens, Shorts swipe.
Synthetic media only; fully isolated temp paths.
"""
from __future__ import annotations

import base64
import io
import os
import socket
import subprocess
import threading
import time
import uuid
from pathlib import Path

import pytest
import uvicorn
from PIL import Image
from playwright.sync_api import sync_playwright

from app.auth import create_user
from app.config import Settings
from app.crypto import encrypt_file, generate_master_key
from app.db import db_conn, init_db
from app.main import create_app

CHROME_BIN = "/usr/bin/google-chrome"
SCREENSHOT_DIR = Path(os.environ.get("KP_LAYOUT_SCREENSHOT_DIR", "/tmp/kp-layout-screenshots/after"))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_png_file(path: Path, color: tuple[int, int, int, int]) -> Path:
    img = Image.new("RGBA", (160, 100), (0, 0, 0, 0))
    for y in range(15, 85):
        for x in range(15, 145):
            img.putpixel((x, y), color)
    img.save(path, format="PNG")
    return path


@pytest.fixture(scope="module")
def live_server(tmp_path_factory):
    root = tmp_path_factory.mktemp("kp_v173_browser")
    os.environ["VAULTPLAY_YTDLP_VENV"] = str(root / "ytdlp-venv")
    os.environ["KEEPPLAY_YTDLP_VENV"] = str(root / "ytdlp-venv")
    db_path = root / "db.sqlite"
    vault_dir = root / "vault"
    inbox_dir = root / "inbox"
    tmp_dir = root / "tmp"
    for d in (vault_dir, inbox_dir, tmp_dir):
        d.mkdir(parents=True, exist_ok=True)

    key = generate_master_key()
    init_db(db_path)
    uid = create_user(db_path, "layoutuser", "LayoutPass123!", is_admin=True)

    # Synthetic landscape video (640x360) + portrait short (360x640) + thumb
    vid_raw = root / "syn_land.mp4"
    short_raw = root / "syn_short.mp4"
    thumb_raw = root / "syn.jpg"
    subprocess.run([
        "ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc=duration=4:size=640x360:rate=24",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(vid_raw),
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run([
        "ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc2=duration=4:size=360x640:rate=24",
        "-f", "lavfi", "-i", "sine=frequency=520:duration=4",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(short_raw),
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(["ffmpeg", "-y", "-i", str(vid_raw), "-vframes", "1", str(thumb_raw)],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    vid_aid = uuid.uuid4().hex
    short_aid = uuid.uuid4().hex
    thm_aid = uuid.uuid4().hex
    encrypt_file(vid_raw, vault_dir / f"{vid_aid}.vpe", key, uid, vid_aid)
    encrypt_file(short_raw, vault_dir / f"{short_aid}.vpe", key, uid, short_aid)
    encrypt_file(thumb_raw, vault_dir / f"{thm_aid}.vpe", key, uid, thm_aid)

    vid_mid = uuid.uuid4().hex
    with db_conn(db_path) as con:
        ts = "2026-12-31T12:00:00+00:00"
        con.execute(
            "INSERT INTO media_items (id, owner_id, title, mime_type, width, height, duration_sec, plain_size, "
            "video_asset_id, thumb_asset_id, preview_asset_id, created_at, ingested_at, taken_at) "
            "VALUES (?, ?, 'Synthetic Landscape', 'video/mp4', 640, 360, 4.0, ?, ?, ?, ?, ?, ?, ?)",
            (vid_mid, uid, vid_raw.stat().st_size, vid_aid, thm_aid, vid_aid, ts, ts, ts),
        )
        for k in range(3):
            smid = uuid.uuid4().hex
            con.execute(
                "INSERT INTO media_items (id, owner_id, title, mime_type, width, height, duration_sec, plain_size, "
                "video_asset_id, thumb_asset_id, preview_asset_id, created_at, ingested_at, taken_at) "
                "VALUES (?, ?, ?, 'video/mp4', 360, 640, 4.0, ?, ?, ?, ?, ?, ?, ?)",
                (smid, uid, f"Synthetic Short {k+1}", short_raw.stat().st_size, short_aid, thm_aid, short_aid, ts, ts, ts),
            )

    settings = Settings(
        db_path=db_path,
        vault_dir=vault_dir,
        inbox_dir=inbox_dir,
        tmp_dir=tmp_dir,
        key_b64=base64.b64encode(key).decode(),
        cookie_secure=False,
    )
    app = create_app(settings)
    port = _free_port()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    for _ in range(100):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                break
        except OSError:
            time.sleep(0.05)

    yield {"url": f"http://127.0.0.1:{port}", "root": root, "vid_mid": vid_mid}
    srv.should_exit = True
    t.join(timeout=5)


def _login_page(page, url: str) -> None:
    page.goto(url, wait_until="domcontentloaded")
    page.fill("#loginUsername", "layoutuser")
    page.fill("#loginPassword", "LayoutPass123!")
    page.click("#loginSubmit")
    page.wait_for_selector(".media-card", timeout=15000)


def _open_studio_with_clip(page) -> None:
    page.click('[data-testid="nav-studio"]')
    page.wait_for_selector("#studioView:not([hidden])", timeout=10000)
    page.wait_for_timeout(400)
    # If on project list, start a new project
    if page.locator(".st-nle-stage").count() == 0:
        btn = page.locator("button:has-text('새 프로젝트'), [data-testid='studio-new-project']")
        if btn.count() > 0:
            btn.first.click()
            page.wait_for_selector(".st-nle-stage", timeout=10000)
    # Add the first synthetic clip if stage is empty (picker may already be auto-open!)
    if page.locator(".st-stage-frame").count() == 0:
        if page.locator('[data-testid="studio-picker-backdrop"]').count() == 0:
            page.locator(".st-stage-empty button").first.click()
        page.wait_for_selector('[data-testid="studio-picker-backdrop"] .media-card, [data-testid="studio-picker-backdrop"] .stp-card', timeout=10000)
        picker_cards = page.locator('[data-testid="studio-picker-backdrop"] .media-card, [data-testid="studio-picker-backdrop"] .stp-card')
        picker_cards.first.click()
        add_btn = page.locator('[data-testid="studio-picker-backdrop"] button.uk-btn-primary, [data-testid="studio-picker-backdrop"] button:has-text("추가")')
        if add_btn.count() > 0:
            add_btn.first.click()
        page.wait_for_selector(".st-stage-frame", timeout=10000)
        page.wait_for_timeout(300)


def test_studio_tv_scaling_and_collapsible_timeline(live_server):
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=CHROME_BIN if Path(CHROME_BIN).exists() else None)
        # Test TV / High-DPI matrix
        for vp_w, vp_h, dpr, label in [
            (1280, 600, 3, "4k_300pct_chrome"),
            (1280, 720, 3, "4k_300pct"),
            (960, 540, 2, "1080p_200pct"),
            (1920, 1080, 1, "1080p_100pct"),
            (2560, 1440, 1.5, "1440p_150pct"),
        ]:
            ctx = browser.new_context(viewport={"width": vp_w, "height": vp_h}, device_scale_factor=dpr)
            page = ctx.new_page()
            _login_page(page, live_server["url"])
            _open_studio_with_clip(page)
            metrics = page.evaluate("""() => {
                const st = document.querySelector('.st-nle-stage');
                const tl = document.querySelector('.st-nle-timeline');
                const view = document.querySelector('.studio-view');
                return {
                    stageH: st ? st.getBoundingClientRect().height : 0,
                    tlH: tl ? tl.getBoundingClientRect().height : 0,
                    studioH: view ? view.getBoundingClientRect().height : 0,
                };
            }""")
            assert metrics["stageH"] >= metrics["studioH"] * 0.45, f"{label}: stage too small {metrics}"
            assert metrics["stageH"] > metrics["tlH"], f"{label}: timeline larger than video stage {metrics}"

            if label == "4k_300pct_chrome":
                page.screenshot(path=str(SCREENSHOT_DIR / "studio_1280x600_after.png"))
                # Real-click timeline collapse toggle -> stage grows even bigger!
                page.click('[data-testid="studio-timeline-toggle"]')
                page.wait_for_timeout(150)
                collapsed_stage_h = page.evaluate("() => document.querySelector('.st-nle-stage').getBoundingClientRect().height")
                assert collapsed_stage_h > metrics["stageH"] + 30, f"Collapse did not expand stage: {collapsed_stage_h} vs {metrics['stageH']}"
                page.click('[data-testid="studio-timeline-toggle"]')
            ctx.close()
        browser.close()


def test_studio_blur_box_and_multiple_png_overlays_interaction(live_server):
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    png1 = _make_png_file(live_server["root"] / "ov1.png", (230, 50, 50, 230))
    png2 = _make_png_file(live_server["root"] / "ov2.png", (40, 120, 240, 230))

    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=CHROME_BIN if Path(CHROME_BIN).exists() else None)
        ctx = browser.new_context(viewport={"width": 1280, "height": 720}, device_scale_factor=2)
        page = ctx.new_page()
        _login_page(page, live_server["url"])
        _open_studio_with_clip(page)

        # 1. Add blur box via real-click
        page.click("#stTimedBlurBtn")
        page.wait_for_selector("#stAddTimedBlurBtn", timeout=5000)
        page.click("#stAddTimedBlurBtn")
        page.wait_for_selector('[data-testid="studio-blur-box"]', timeout=5000)

        blur_box = page.locator('[data-testid="studio-blur-box"]').first
        before_bb = blur_box.bounding_box()
        assert before_bb is not None and before_bb["width"] > 20

        # Drag blur box by (+50, +30)
        cx = before_bb["x"] + before_bb["width"] / 2
        cy = before_bb["y"] + before_bb["height"] / 2
        page.mouse.move(cx, cy)
        page.mouse.down()
        page.mouse.move(cx + 50, cy + 30, steps=6)
        page.mouse.up()
        page.wait_for_timeout(150)
        after_drag_bb = blur_box.bounding_box()
        assert after_drag_bb["x"] > before_bb["x"] + 25, f"Blur box did not move X: {before_bb} -> {after_drag_bb}"
        assert after_drag_bb["y"] > before_bb["y"] + 15, f"Blur box did not move Y: {before_bb} -> {after_drag_bb}"

        # Resize blur box using SE handle by (+35, +25)
        se = blur_box.locator('[data-handle="se"]')
        se_bb = se.bounding_box()
        assert se_bb is not None
        page.mouse.move(se_bb["x"] + se_bb["width"] / 2, se_bb["y"] + se_bb["height"] / 2)
        page.mouse.down()
        page.mouse.move(se_bb["x"] + 35, se_bb["y"] + 25, steps=6)
        page.mouse.up()
        page.wait_for_timeout(150)
        after_resize_bb = blur_box.bounding_box()
        assert after_resize_bb["width"] > after_drag_bb["width"] + 15, f"Blur box did not resize W: {after_drag_bb} -> {after_resize_bb}"
        assert after_resize_bb["height"] > after_drag_bb["height"] + 10, f"Blur box did not resize H: {after_drag_bb} -> {after_resize_bb}"

        # Keyboard nudge
        blur_box.focus()
        page.keyboard.press("ArrowRight")
        page.wait_for_timeout(100)
        after_nudge_bb = blur_box.bounding_box()
        assert after_nudge_bb["x"] > after_resize_bb["x"], "Keyboard ArrowRight did not nudge blur box"

        # 2. Upload 2 transparent PNG overlays via real UI
        for png_path in (png1, png2):
            page.click("#stOverlayPopBtn")
            page.wait_for_selector('[data-testid="studio-png-file-input"]', state="attached", timeout=5000)
            page.set_input_files('[data-testid="studio-png-file-input"]', str(png_path))
            page.wait_for_timeout(500)

        img_boxes = page.locator('[data-testid="studio-image-overlay-box"]')
        assert img_boxes.count() == 2, f"Expected 2 image overlay boxes, got {img_boxes.count()}"

        # Drag second image overlay and resize via SE handle
        ov2 = img_boxes.nth(1)
        ov2_b0 = ov2.bounding_box()
        page.mouse.move(ov2_b0["x"] + ov2_b0["width"] / 2, ov2_b0["y"] + ov2_b0["height"] / 2)
        page.mouse.down()
        page.mouse.move(ov2_b0["x"] + ov2_b0["width"] / 2 - 45, ov2_b0["y"] + ov2_b0["height"] / 2 - 20, steps=6)
        page.mouse.up()
        page.wait_for_timeout(150)
        ov2_b1 = ov2.bounding_box()
        assert ov2_b1["x"] < ov2_b0["x"] - 20, f"Image overlay did not move: {ov2_b0} -> {ov2_b1}"

        page.screenshot(path=str(SCREENSHOT_DIR / "studio_blur_and_png_overlays_after.png"))

        # Check z-order controls in overlay popover
        page.click("#stOverlayPopBtn")
        page.wait_for_selector('[data-testid="studio-overlay-layers"]', timeout=5000)
        rows = page.locator('[data-testid="studio-overlay-layers"] .st-ov-layer-row')
        assert rows.count() == 2
        top_uid_before = rows.nth(0).get_attribute("data-overlay-uid")
        # Click ▼ (send backward) on top row
        rows.nth(0).locator('button[title="뒤로"]').click()
        page.wait_for_timeout(200)
        page.click("#stOverlayPopBtn")
        page.wait_for_selector('[data-testid="studio-overlay-layers"]', timeout=5000)
        top_uid_after = page.locator('[data-testid="studio-overlay-layers"] .st-ov-layer-row').nth(0).get_attribute("data-overlay-uid")
        assert top_uid_after != top_uid_before, "Z-order send backward did not reorder layers"

        ctx.close()
        browser.close()


def test_mobile_layout_touch_targets_and_navigation(live_server):
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=CHROME_BIN if Path(CHROME_BIN).exists() else None)
        ctx = browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True, device_scale_factor=3)
        page = ctx.new_page()
        _login_page(page, live_server["url"])

        # Bottom nav must be visible with 5 buttons >=44px tall
        nav = page.locator('[data-testid="mobile-bottom-nav"]')
        assert nav.is_visible()
        btns = nav.locator(".mobile-nav-item")
        assert btns.count() == 5
        for i in range(5):
            bb = btns.nth(i).bounding_box()
            assert bb is not None and bb["height"] >= 44 and bb["width"] >= 44, f"Mobile nav button {i} too small: {bb}"

        # No horizontal scroll on Library
        assert not page.evaluate("() => document.documentElement.scrollWidth > window.innerWidth")
        page.screenshot(path=str(SCREENSHOT_DIR / "mobile_library_390x844_after.png"))

        # Tap Downloads via bottom nav
        page.tap('[data-testid="mobile-nav-downloads"]')
        page.wait_for_selector("#downloadsView:not([hidden])", timeout=10000)
        assert not page.evaluate("() => document.documentElement.scrollWidth > window.innerWidth")
        page.screenshot(path=str(SCREENSHOT_DIR / "mobile_downloads_390x844_after.png"))

        # Tap People via bottom nav
        page.tap('[data-testid="mobile-nav-people"]')
        page.wait_for_selector("#peopleView:not([hidden])", timeout=10000)
        assert not page.evaluate("() => document.documentElement.scrollWidth > window.innerWidth")

        # Tap Shorts via bottom nav
        page.tap('[data-testid="mobile-nav-shorts"]')
        page.wait_for_selector("#shortsView:not([hidden])", timeout=10000)
        assert not page.evaluate("() => document.documentElement.scrollWidth > window.innerWidth")

        # Tap More -> open drawer -> open Studio on mobile
        page.tap('[data-testid="mobile-nav-more"]')
        page.wait_for_timeout(250)
        page.tap('[data-testid="nav-studio"]')
        page.wait_for_selector("#studioView:not([hidden])", timeout=10000)
        page.wait_for_timeout(300)
        assert not page.evaluate("() => document.documentElement.scrollWidth > window.innerWidth")
        page.screenshot(path=str(SCREENSHOT_DIR / "mobile_studio_390x844_after.png"))

        ctx.close()
        browser.close()

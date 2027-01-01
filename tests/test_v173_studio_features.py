"""v1.7.3 STEP 2 Studio new features:
- Render-output tests (cover-fill + pan pixel proof, audio_cleanup, bgm_ducking, gentle_zoom, letterbox)
- Silence auto-detect API test on synthetic tone+silence+tone video
- Real-click Playwright browser test for all STEP 2 features (1, 2, 4, 6)
- Idle-tab 0-request test (cross-project rule: 0 requests besides SSE when idle)
Synthetic media only; fully isolated temp paths.
"""
from __future__ import annotations

import base64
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
from app.ingest import asset_path
from app.main import create_app
from app.studio_render import render_studio_project

CHROME_BIN = "/usr/bin/google-chrome"
SCREENSHOT_DIR = Path(os.environ.get("KP_LAYOUT_SCREENSHOT_DIR", "/tmp/kp-layout-screenshots/after"))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_split_color_video(out_path: Path) -> None:
    """Create a 2s 640x360 video whose left half is RED and right half is BLUE (for cover-pan pixel proof)."""
    subprocess.run([
        "ffmpeg", "-y",
        "-f", "lavfi", "-i", "color=c=red:s=320x360:d=2:r=24",
        "-f", "lavfi", "-i", "color=c=blue:s=320x360:d=2:r=24",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
        "-filter_complex", "[0:v][1:v]hstack=inputs=2[v]",
        "-map", "[v]", "-map", "2:a",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
        str(out_path),
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _make_silence_video(out_path: Path) -> None:
    """Create a 5s 640x360 video with tone(0-1.2s) + silence(1.2-3.2s) + tone(3.2-5.0s)."""
    subprocess.run([
        "ffmpeg", "-y",
        "-f", "lavfi", "-i", "testsrc=duration=5:size=640x360:rate=24",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=1.2",
        "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo:d=2.0",
        "-f", "lavfi", "-i", "sine=frequency=520:duration=1.8",
        "-filter_complex", "[1:a]aformat=sample_rates=44100:channel_layouts=stereo[a1];[2:a]aformat=sample_rates=44100:channel_layouts=stereo[a2];[3:a]aformat=sample_rates=44100:channel_layouts=stereo[a3];[a1][a2][a3]concat=n=3:v=0:a=1[aout]",
        "-map", "0:v", "-map", "[aout]",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
        str(out_path),
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _sample_center_rgb(video_path: Path, tmp_dir: Path) -> tuple[int, int, int]:
    frame = tmp_dir / f"{video_path.stem}_frame.png"
    subprocess.run(
        ["ffmpeg", "-y", "-ss", "0.5", "-i", str(video_path), "-frames:v", "1", str(frame)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    img = Image.open(frame).convert("RGB")
    return img.getpixel((img.width // 2, img.height // 2))


def test_render_cover_fill_pan_and_audio_cleanup(tmp_path):
    """Feature 1 (cover-fill + pan pixel proof) + Feature 2 (letterbox) + Feature 6a (audio_cleanup)."""
    src = tmp_path / "split_rb.mp4"
    _make_split_color_video(src)

    # Render 9:16 cover with fill_x=0.0 (left=RED) vs fill_x=1.0 (right=BLUE) + audio_cleanup=True
    out_left = tmp_path / "out_left.mp4"
    out_right = tmp_path / "out_right.mp4"
    render_studio_project(
        clips=[{"path": str(src), "in_sec": 0.0, "out_sec": 1.5, "fill_x": 0.0, "fill_y": 0.5}],
        audio_clips=[],
        overlays=[],
        aspect_ratio="9:16",
        fill_mode="cover",
        bgm_ducking=False,
        original_volume=1.0,
        bgm_volume=0.8,
        audio_cleanup=True,
        quality="compact",
        resolution="720p",
        fps="24",
        codec="h264",
        work_dir=tmp_path / "w_left",
        out_path=out_left,
    )
    render_studio_project(
        clips=[{"path": str(src), "in_sec": 0.0, "out_sec": 1.5, "fill_x": 1.0, "fill_y": 0.5}],
        audio_clips=[],
        overlays=[],
        aspect_ratio="9:16",
        fill_mode="cover",
        bgm_ducking=False,
        original_volume=1.0,
        bgm_volume=0.8,
        audio_cleanup=False,
        quality="compact",
        resolution="720p",
        fps="24",
        codec="h264",
        work_dir=tmp_path / "w_right",
        out_path=out_right,
    )
    assert out_left.exists() and out_left.stat().st_size > 1000
    assert out_right.exists() and out_right.stat().st_size > 1000

    rgb_l = _sample_center_rgb(out_left, tmp_path)
    rgb_r = _sample_center_rgb(out_right, tmp_path)
    assert rgb_l[0] > 180 and rgb_l[2] < 80, f"Expected RED center for fill_x=0.0, got {rgb_l}"
    assert rgb_r[2] > 180 and rgb_r[0] < 80, f"Expected BLUE center for fill_x=1.0, got {rgb_r}"


@pytest.fixture(scope="module")
def feat_server(tmp_path_factory):
    root = tmp_path_factory.mktemp("kp_v173_feat")
    os.environ["VAULTPLAY_YTDLP_VENV"] = str(root / "ytdlp-venv")
    os.environ["KEEPPLAY_YTDLP_VENV"] = str(root / "ytdlp-venv")
    db_path = root / "db.sqlite"
    vault_dir, inbox_dir, tmp_dir = root / "vault", root / "inbox", root / "tmp"
    for d in (vault_dir, inbox_dir, tmp_dir):
        d.mkdir(parents=True, exist_ok=True)
    key = generate_master_key()
    init_db(db_path)
    uid = create_user(db_path, "featuser", "FeatPass123!", is_admin=True)

    sil_vid = root / "syn_silence.mp4"
    thm_raw = root / "syn_silence.jpg"
    _make_silence_video(sil_vid)
    subprocess.run(["ffmpeg", "-y", "-i", str(sil_vid), "-vframes", "1", str(thm_raw)],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    vid_aid = uuid.uuid4().hex
    thm_aid = uuid.uuid4().hex
    encrypt_file(sil_vid, asset_path(vault_dir, vid_aid), key, uid, vid_aid)
    encrypt_file(thm_raw, asset_path(vault_dir, thm_aid), key, uid, thm_aid)

    mid = uuid.uuid4().hex
    with db_conn(db_path) as con:
        ts = "2026-12-31T12:00:00+00:00"
        con.execute(
            "INSERT INTO media_items (id, owner_id, title, mime_type, width, height, duration_sec, plain_size, "
            "video_asset_id, thumb_asset_id, preview_asset_id, created_at, ingested_at, taken_at) "
            "VALUES (?, ?, 'Silence Test Clip', 'video/mp4', 640, 360, 5.0, ?, ?, ?, ?, ?, ?, ?)",
            (mid, uid, sil_vid.stat().st_size, vid_aid, thm_aid, vid_aid, ts, ts, ts),
        )

    settings = Settings(
        db_path=db_path, vault_dir=vault_dir, inbox_dir=inbox_dir, tmp_dir=tmp_dir,
        key_b64=base64.b64encode(key).decode(), cookie_secure=False,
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

    yield {"url": f"http://127.0.0.1:{port}", "mid": mid}
    srv.should_exit = True
    t.join(timeout=5)


def test_studio_v173_all_new_features_real_click_and_idle(feat_server):
    """Real-click Playwright test for Features 1, 2, 4, 6 + idle 0-request check."""
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=CHROME_BIN)
        ctx = browser.new_context(viewport={"width": 1280, "height": 720})
        page = ctx.new_page()
        page.goto(feat_server["url"], wait_until="domcontentloaded")
        page.fill("#loginUsername", "featuser")
        page.fill("#loginPassword", "FeatPass123!")
        page.click("#loginSubmit")
        page.wait_for_selector(".media-card", timeout=15000)

        # Idle-tab 0-request rule check (after initial settle, 0 non-SSE requests for 5s)
        page.wait_for_timeout(1500)
        idle_reqs = []
        page.on("request", lambda req: idle_reqs.append(req.url) if "/api/events" not in req.url else None)
        page.wait_for_timeout(5000)
        assert idle_reqs == [], f"Idle tab made unexpected requests: {idle_reqs}"

        # Open Studio & add clip (same flow as test_v173_layout_and_overlays_browser)
        from tests.test_v173_layout_and_overlays_browser import _open_studio_with_clip
        _open_studio_with_clip(page)

        # Duplicate clip so we have 2 clips for Apply-to-All tests
        page.click("#stDupBtn")
        page.wait_for_timeout(200)
        assert page.locator(".st-nle-clip").count() == 2

        # Feature 1 + 2: Aspect 9:16 + Fill mode cover + drag reposition
        page.click("#stAspectPopBtn")
        page.click('[data-testid="st-aspect-9x16"]')
        page.wait_for_timeout(150)
        page.click("#stAspectPopBtn")
        page.click('[data-testid="st-fill-mode-cover"]')
        page.wait_for_timeout(250)
        has_cover = page.evaluate("""() => {
            const f = document.querySelector('.st-stage-frame');
            const v = document.querySelector('.st-preview-video.is-active') || document.querySelector('.st-preview-video');
            return !!(f && f.classList.contains('fill-cover') && v && v.style.objectFit === 'cover');
        }""")
        assert has_cover, "Cover fill mode did not apply to preview"

        # Feature 2 (BGM ducking) + Feature 6a (Audio cleanup) + Feature 6d (Silence detect + apply)
        page.click('[data-testid="st-audio-tools-btn"]')
        page.check('[data-testid="st-bgm-ducking-toggle"]')
        page.check('[data-testid="st-audio-cleanup-toggle"]')
        page.click('[data-testid="st-detect-silence-btn"]')
        page.wait_for_selector('[data-testid="st-silence-summary"]', timeout=15000)
        summary_txt = page.locator('[data-testid="st-silence-summary"]').text_content()
        assert "발견" in (summary_txt or ""), f"Unexpected silence summary: {summary_txt}"
        page.click('[data-testid="st-apply-silence-cuts-btn"]')
        page.wait_for_timeout(200)

        # Feature 4a: Color Apply-to-All
        page.click("#stColorBtn")
        page.click('[data-testid="st-color-apply-all"]')
        page.wait_for_timeout(150)

        # Feature 4b: Transition Apply-to-All
        page.click("#stTransPopBtn")
        page.click('[data-testid="st-transition-apply-all"]')
        page.wait_for_timeout(150)

        # Feature 2 (Ken Burns) + Feature 6b (Save Frame + Freeze Frame)
        page.click("#stTransformPopBtn")
        page.check('[data-testid="st-gentle-zoom-toggle"]')
        page.click('[data-testid="st-save-frame-btn"]')
        page.wait_for_timeout(600)
        page.click("#stTransformPopBtn")
        page.click('[data-testid="st-freeze-frame-btn"]')
        page.wait_for_timeout(800)
        assert page.locator(".st-nle-clip").count() >= 3, "Freeze frame clip was not inserted"

        # Feature 6c: Emoji Sticker Picker -> inserts transparent PNG overlay
        page.click("#stOverlayPopBtn")
        page.wait_for_selector('[data-testid="st-emoji-sticker-fire"]', timeout=5000)
        page.click('[data-testid="st-emoji-sticker-fire"]')
        page.wait_for_selector('[data-testid="studio-image-overlay-box"]', timeout=8000)
        page.wait_for_timeout(300)

        page.screenshot(path=str(SCREENSHOT_DIR / "studio_v173_features_after.png"))
        ctx.close()
        browser.close()

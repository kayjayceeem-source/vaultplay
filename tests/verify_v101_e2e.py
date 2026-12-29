"""KeepPlay v1.0.1 Playwright E2E verification, 4 screenshots & mock before/after benchmarks."""

from __future__ import annotations

import json
import os
import socket
import statistics
import subprocess
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

import uvicorn
from PIL import Image, ImageDraw
from playwright.sync_api import sync_playwright

from app.auth import create_user
from app.config import Settings
from app.db import db_conn
from app.ingest import encrypt_and_register_video
from app.main import create_app
from app.proxy import generate_proxy_for_media

OUT_DIR = Path(__file__).resolve().parents[1] / "artifacts" / "vaultplay-v101-shots"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_demo_video(path: Path, color: str, width: int = 1920, height: int = 1080, dur: float = 4.0) -> Path:
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"testsrc2=size={width}x{height}:rate=24:duration={dur}",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={dur}",
            "-vf", f"drawbox=x=0:y=0:w=iw:h=ih:color={color}@0.22:t=fill",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
            "-c:a", "aac", "-b:a", "128k", "-shortest", str(path),
        ],
        check=True,
    )
    return path


def _make_demo_mp3(path: Path, freq: int = 523, dur: float = 8.0) -> Path:
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={dur}",
            "-c:a", "libmp3lame", "-b:a", "192k", str(path),
        ],
        check=True,
    )
    return path


def _make_demo_photo(path: Path) -> Path:
    img = Image.new("RGB", (1280, 800), (24, 34, 54))
    draw = ImageDraw.Draw(img)
    for i in range(0, 1280, 80):
        draw.rectangle([i, 0, i + 40, 800], fill=(38 + (i % 120), 82 + (i % 90), 170))
    draw.ellipse([360, 160, 920, 640], fill=(245, 166, 35), outline=(255, 255, 255), width=6)
    img.save(path, format="JPEG", quality=92)
    return path


def _bench_thumb_sizes_and_latency(base_url: str, cookie: str, media_id: str, thumb_rev: str, sample_video: Path, tmp_dir: Path) -> dict:
    # Measure old -q:v 3 JPEG vs new -q:v 5 JPEG on the same 1080p frame
    old_jpg = tmp_dir / "old_q3.jpg"
    new_jpg = tmp_dir / "new_q5.jpg"
    for q, dst in [("3", old_jpg), ("5", new_jpg)]:
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-ss", "1.0", "-i", str(sample_video), "-frames:v", "1", "-vf", "scale='min(640,iw)':-2", "-q:v", q, str(dst)],
            check=True,
        )
    old_q3_bytes = old_jpg.stat().st_size
    new_q5_bytes = new_jpg.stat().st_size

    url = f"{base_url}/api/media/{media_id}/thumb?v={thumb_rev}"

    # Cold WebP request (decrypt + transcode + cache put)
    req_w = urllib.request.Request(url, headers={"Cookie": cookie, "Accept": "image/webp,*/*"})
    t0 = time.perf_counter()
    with urllib.request.urlopen(req_w) as resp:
        webp_bytes = resp.read()
        webp_ct = resp.headers.get("Content-Type")
        webp_cc = resp.headers.get("Cache-Control")
        webp_vary = resp.headers.get("Vary")
    cold_webp_ms = (time.perf_counter() - t0) * 1000.0

    # Cold JPEG request (decrypt + orig cache put)
    req_j = urllib.request.Request(url, headers={"Cookie": cookie, "Accept": "image/jpeg"})
    with urllib.request.urlopen(req_j) as resp:
        jpeg_bytes = resp.read()

    # Warm LRU WebP latency (50 requests)
    warm_times = []
    for _ in range(50):
        t_s = time.perf_counter()
        with urllib.request.urlopen(req_w) as resp:
            resp.read()
        warm_times.append((time.perf_counter() - t_s) * 1000.0)

    return {
        "old_q3_jpeg_bytes": old_q3_bytes,
        "new_q5_jpeg_bytes": new_q5_bytes,
        "served_jpeg_bytes": len(jpeg_bytes),
        "served_webp_bytes": len(webp_bytes),
        "webp_vs_old_q3_reduction_pct": round((1 - len(webp_bytes) / max(1, old_q3_bytes)) * 100, 1),
        "webp_vs_new_q5_reduction_pct": round((1 - len(webp_bytes) / max(1, len(jpeg_bytes))) * 100, 1),
        "webp_content_type": webp_ct,
        "webp_cache_control": webp_cc,
        "webp_vary": webp_vary,
        "cold_webp_ms": round(cold_webp_ms, 2),
        "warm_lru_median_ms": round(statistics.median(warm_times), 2),
        "warm_lru_p95_ms": round(sorted(warm_times)[int(len(warm_times) * 0.95)], 2),
    }


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="kp-v101-e2e-") as td:
        root = Path(td)
        cfg = Settings(
            db_path=root / "keepplay.db",
            inbox_dir=root / "inbox",
            vault_dir=root / "vault",
            cookie_secure=False,
            enable_worker=False,
        )
        key = os.urandom(32)
        app = create_app(settings=cfg, master_key=key)
        admin_id = create_user(cfg.db_path, "kaycee", "AdminPass123!", is_admin=True)

        # Create real proxied 1080p video (v0.2.3.1 lesson!), audio clip, photo, plus 13 extra cards to verify lazy threshold (12)
        vid1080 = _make_demo_video(root / "demo_1080p_music_clip.mp4", "dodgerblue", width=1920, height=1080, dur=4.0)
        mp3_clip = _make_demo_mp3(root / "demo_audio_track.mp3", freq=523, dur=8.0)
        photo_img = _make_demo_photo(root / "demo_landscape_photo.jpg")

        def _reg(src: Path, seq: int) -> str:
            res = encrypt_and_register_video(
                settings=cfg,
                master_key=key,
                owner_id=admin_id,
                src_path=src,
                source_name=src.name,
                file_size=src.stat().st_size,
                sha256_hex=f"{seq:064x}",
                default_channel="데모 보관함",
            )
            return str(res["id"] if isinstance(res, dict) else res)
        vid_id = _reg(vid1080, 1)
        assert vid_id
        # Generate real 720p proxy for 1080p video!
        assert generate_proxy_for_media(cfg, key, vid_id)

        mp3_id = _reg(mp3_clip, 2)
        photo_id = _reg(photo_img, 3)
        assert mp3_id and photo_id

        # Add 12 small filler photos so grid has 15 items (> 12 threshold)
        for idx in range(12):
            p = root / f"card_{idx:02d}.jpg"
            Image.new("RGB", (640, 360), (30 + idx * 15, 70 + idx * 10, 140)).save(p, format="JPEG", quality=85)
            _reg(p, 10 + idx)

        with db_conn(cfg.db_path) as con:
            vrow = con.execute("SELECT thumb_asset_id FROM media_items WHERE id = ?", (vid_id,)).fetchone()
            vid_thumb_rev = str(vrow["thumb_asset_id"])

        port = _free_port()
        base_url = f"http://127.0.0.1:{port}"
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
        th = threading.Thread(target=server.run, daemon=True)
        th.start()
        for _ in range(50):
            try:
                urllib.request.urlopen(f"{base_url}/healthz", timeout=1)
                break
            except Exception:
                time.sleep(0.1)

        try:
            with sync_playwright() as p:
                exe = next((c for c in ["/usr/bin/google-chrome", "/usr/bin/google-chrome", "/usr/bin/chromium", "/usr/bin/chromium-browser"] if c and Path(c).exists()), None)
                browser = p.chromium.launch(headless=True, **({"executable_path": exe} if exe else {}))
                context = browser.new_context(viewport={"width": 1440, "height": 900})
                page = context.new_page()

                requested_urls: list[str] = []
                thumb_responses: list[dict] = []
                console_errors: list[str] = []

                page.on("request", lambda req: requested_urls.append(req.url))
                page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)

                def _on_resp(resp):
                    if "/thumb" in resp.url:
                        thumb_responses.append({
                            "url": resp.url,
                            "status": resp.status,
                            "ct": resp.headers.get("content-type", ""),
                            "cc": resp.headers.get("cache-control", ""),
                        })

                page.on("response", _on_resp)

                page.goto(base_url, wait_until="networkidle")
                # Login
                page.fill("#loginUsername", "kaycee")
                page.fill("#loginPassword", "AdminPass123!")
                page.click('#loginForm button[type="submit"]')
                page.wait_for_selector(".media-card", timeout=10000)
                console_errors.clear()
                page.wait_for_timeout(400)

                # Extract cookie for direct Python benchmark
                cookies = context.cookies()
                cookie_hdr = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
                thumb_bench = _bench_thumb_sizes_and_latency(
                    base_url, cookie_hdr, vid_id, vid_thumb_rev, vid1080, root
                )

                # Verify grid thumbnail attributes (?v=, fetchpriority=high on first 12, loading=lazy on 13+)
                grid_attrs = page.evaluate("""() => {
                    const imgs = Array.from(document.querySelectorAll('.media-thumb-img'));
                    return imgs.map((im, i) => ({
                        i,
                        loading: im.getAttribute('loading'),
                        decoding: im.getAttribute('decoding'),
                        fetchpriority: im.getAttribute('fetchpriority'),
                        src: im.getAttribute('src') || ''
                    }));
                }""")
                assert len(grid_attrs) >= 14, f"Expected >=14 thumb imgs, got {len(grid_attrs)}"
                assert grid_attrs[0]["fetchpriority"] == "high"
                assert grid_attrs[0]["decoding"] == "async"
                assert "?v=" in grid_attrs[0]["src"] and "?r=" not in grid_attrs[0]["src"]
                assert grid_attrs[12]["loading"] == "lazy"

                # Verify WebP + immutable on actual browser thumbnail responses
                assert len(thumb_responses) > 0
                assert all(r["ct"] == "image/webp" for r in thumb_responses if r["status"] == 200), thumb_responses
                assert all("immutable" in r["cc"] for r in thumb_responses if r["status"] == 200), thumb_responses

                # ASSERT: 0 editor scripts/css loaded on initial page load!
                editor_reqs_init = [u for u in requested_urls if "/static/editor" in u]
                assert editor_reqs_init == [], f"Editor assets loaded on initial load: {editor_reqs_init}"

                # Open 1080p proxied video in QuickView (passive viewing)
                page.click(f'.media-card[data-media-id="{vid_id}"]')
                page.wait_for_selector("#qlVideoStage:not([hidden])", timeout=5000)
                page.wait_for_timeout(400)

                # ASSERT: STILL 0 editor scripts/css loaded during passive QuickView playback!
                editor_reqs_view = [u for u in requested_urls if "/static/editor" in u]
                assert editor_reqs_view == [], f"Editor assets loaded during passive viewing: {editor_reqs_view}"

                # 1. Switch to Floating Mini-Player (QuickView mini) and enter Edit -> Extract Audio MUST BE HIDDEN
                page.click("#qlFloatBtn")
                page.wait_for_timeout(300)
                # Hover float edit button first to test hover pre-warming!
                page.hover("#qlFloatEditBtn")
                page.wait_for_timeout(150)
                page.click("#qlFloatEditBtn")
                page.wait_for_selector("#qlEditDock:not([hidden])", timeout=5000)
                page.wait_for_timeout(300)

                extract_hidden_in_mini = page.evaluate("""() => {
                    const btn = document.getElementById('edToolExtractAudio');
                    if (!btn) return true;
                    const st = getComputedStyle(btn);
                    return btn.hidden || st.display === 'none' || st.visibility === 'hidden';
                }""")
                assert extract_hidden_in_mini, "Extract Audio MUST be hidden in Video Mini-Player!"
                page.screenshot(path=str(OUT_DIR / "01-video-quickview-edit.png"))

                # 2. Expand to Full View -> Extract Audio MUST BE VISIBLE! Click it to open popover!
                page.click("#qlFloatExpandBtn")
                page.wait_for_timeout(300)
                # Ensure we're in Full View editor mode
                if page.locator("#qlEditDock").is_hidden():
                    page.click("#qlEnterEditBtn")
                    page.wait_for_selector("#qlEditDock:not([hidden])", timeout=5000)
                page.wait_for_timeout(250)
                extract_visible_in_full = page.locator("#edToolExtractAudio").is_visible()
                assert extract_visible_in_full, "Extract Audio MUST be visible in Video Full View!"
                page.click("#edToolExtractAudio")
                page.wait_for_selector("#edAudioExtractPanel:not([hidden])", timeout=5000)
                page.wait_for_timeout(250)
                page.screenshot(path=str(OUT_DIR / "02-video-fullview-audio-extract.png"))

                # Test actual Save from Video Full View Extract Audio!
                page.click("#edVideoAudioSaveBtn")
                page.wait_for_timeout(1500)

                # Close QuickView
                page.keyboard.press("Escape")
                page.wait_for_timeout(250)
                if not page.locator("#quickLookOverlay").is_hidden():
                    page.evaluate("window.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape'}))")
                    page.wait_for_timeout(250)
                if not page.locator("#quickLookOverlay").is_hidden():
                    page.click("#edBackToPlayerBtn")
                    page.wait_for_timeout(150)
                    page.click("#quickLookOverlay", position={"x": 10, "y": 10})
                    page.wait_for_timeout(250)

                # Assert ONLY editor-video.js was loaded so far (NOT editor-audio.js or editor-photo.js!)
                assert any("editor-video.js" in u for u in requested_urls)
                assert not any("editor-audio.js" in u for u in requested_urls)
                assert not any("editor-photo.js" in u for u in requested_urls)

                # 3. Open Audio item -> Hover Edit (pre-warm!) -> Click Edit -> Direct Audio Extract shown, Video-only tools hidden!
                page.click(f'.media-card[data-media-id="{mp3_id}"]')
                page.wait_for_selector("#qlVideoStage:not([hidden])", timeout=5000)
                page.wait_for_timeout(250)
                page.hover("#qlEnterEditBtn")
                page.wait_for_timeout(150)
                page.click("#qlEnterEditBtn")
                page.wait_for_selector("#qlEditDock:not([hidden])", timeout=5000)
                page.wait_for_timeout(300)

                audio_direct_visible = page.locator("#edAudioDirectBar").is_visible()
                video_crop_hidden = not page.locator("#edToolCrop").is_visible()
                assert audio_direct_visible, "Audio direct extract bar MUST be visible for Audio items!"
                assert video_crop_hidden, "Video-only Crop tool MUST be hidden for Audio items!"
                page.screenshot(path=str(OUT_DIR / "03-audio-edit-extract.png"))

                # Close Audio QuickView
                page.click("#edBackToPlayerBtn")
                page.wait_for_timeout(150)
                page.click("#quickLookOverlay", position={"x": 10, "y": 10})
                page.wait_for_timeout(250)

                # 4. Open Photo item -> Hover Edit -> Click Edit -> Activate Crop -> Screenshot!
                page.click(f'.media-card[data-media-id="{photo_id}"]')
                page.wait_for_selector("#qlPhotoStage:not([hidden])", timeout=5000)
                page.wait_for_timeout(250)
                page.hover("#qlPhotoEditBtn")
                page.wait_for_timeout(150)
                page.click("#qlPhotoEditBtn")
                page.wait_for_selector("#photoToolCrop", timeout=5000)
                page.wait_for_timeout(250)
                page.click("#photoToolCrop")
                page.wait_for_selector("#photoCropOverlay:not([hidden])", timeout=5000)
                page.wait_for_timeout(300)
                page.screenshot(path=str(OUT_DIR / "04-photo-edit.png"))

                # Re-open Photo Edit once more to record warm open latency!
                page.click("#photoEdBackBtn")
                page.wait_for_timeout(100)
                page.click("#qlPhotoEditBtn")
                page.wait_for_timeout(150)

                editor_metrics = page.evaluate("() => window.__VP_EDITOR_METRICS__ || {}")
                browser.close()

            assert console_errors == [], f"Browser console errors: {console_errors}"
            report = {
                "ok": True,
                "thumb_bench": thumb_bench,
                "editor_metrics": editor_metrics,
                "thumb_responses_count": len(thumb_responses),
                "screenshots": sorted(p.name for p in OUT_DIR.glob("*.png")),
            }
            print("E2E_REPORT_JSON=" + json.dumps(report, ensure_ascii=False))
        finally:
            server.should_exit = True
            th.join(timeout=5)


if __name__ == "__main__":
    main()


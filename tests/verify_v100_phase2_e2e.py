"""Playwright E2E verification & 10-screenshot showcase for KeepPlay v1.0.0 Phase 2.

Uses 100% synthetic generated demo media (zero personal filenames/data).
Captures 10 crisp 1440x900 PNGs in artifacts/artifacts-v100-p2/.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import uvicorn
from playwright.sync_api import sync_playwright

from app.auth import create_user
from app.config import Settings
from app.db import db_conn
from app.ingest import encrypt_and_register_video
from app.main import create_app
from app.quotas import set_default_quota_mb, set_user_quota

OUT_DIR = Path(__file__).resolve().parents[1] / "artifacts" / "artifacts-v100-p2"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_demo_video(path: Path, color: str, width: int = 640, height: int = 360, dur: float = 2.0) -> Path:
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"testsrc2=size={width}x{height}:rate=24:duration={dur}",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={dur}",
            "-vf", f"drawbox=x=0:y=0:w=iw:h=ih:color={color}@0.18:t=fill",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
            "-c:a", "aac", "-shortest", str(path),
        ],
        check=True,
    )
    return path


def _make_demo_mp3(path: Path, freq: int = 440, dur: float = 12.0) -> Path:
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={dur}",
            "-c:a", "libmp3lame", "-b:a", "192k", str(path),
        ],
        check=True,
    )
    return path


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="kp-p2-e2e-") as td:
        root = Path(td)
        cfg = Settings(
            db_path=root / "keepplay.db",
            inbox_dir=root / "inbox",
            vault_dir=root / "vault",
            enable_worker=False,
        )
        key = os.urandom(32)
        app = create_app(settings=cfg, master_key=key)
        app.state.download_worker.set_url_resolver(lambda *_a, **_k: [(2, 1, 6, "", ("93.184.216.34", 0))])

        admin_id = create_user(cfg.db_path, "kaycee", "AdminPass123!", is_admin=True)
        dad_id = create_user(cfg.db_path, "dad", "DadPass1234!", is_admin=False)
        mom_id = create_user(cfg.db_path, "mom", "MomPass1234!", is_admin=False)
        with db_conn(cfg.db_path) as con:
            set_default_quota_mb(con, 20 * 1024)
            set_user_quota(con, dad_id, mode="limit", quota_mb=50 * 1024)
            set_user_quota(con, mom_id, mode="limit", quota_mb=30 * 1024)

        # Generate clean synthetic media
        v1 = _make_demo_video(root / "Sunrise Mountain Aerial.mp4", "blue", 640, 360, 2.5)
        v2 = _make_demo_video(root / "Ocean Waves Coastline.mp4", "teal", 640, 360, 2.5)
        v3 = _make_demo_video(root / "City Night Timelapse.mp4", "indigo", 360, 640, 2.5)
        v4 = _make_demo_video(root / "Forest Trail Walk.mp4", "green", 640, 360, 2.5)
        m1 = _make_demo_mp3(root / "Ambient Piano Study.mp3", 440, 15.0)
        m2 = _make_demo_mp3(root / "Acoustic Guitar Chill.mp3", 523, 15.0)

        for idx, src in enumerate([v1, v2, v3, v4, m1, m2], start=1):
            encrypt_and_register_video(
                settings=cfg,
                master_key=key,
                owner_id=admin_id,
                src_path=src,
                source_name=src.name,
                file_size=src.stat().st_size,
                sha256_hex=f"{idx:064x}",
                default_channel="데모 보관함",
            )

        # Mock runner for download jobs so E2E runs fast and offline-safe
        dl_src_v = _make_demo_video(root / "dl_sample.mp4", "orange", 480, 270, 1.5)
        dl_src_a = _make_demo_mp3(root / "dl_audio.mp3", 587, 10.0)
        hold_active = threading.Event()

        def _mock_dl_runner(*, job_id, url, preset, options, out_dir, is_canceled, report_progress):
            if "hold-active" in url:
                report_progress(62.0, title="Demo 4K Documentary Trailer", speed="14.2MiB/s", eta="00:08")
                for _ in range(200):
                    if is_canceled() or hold_active.is_set():
                        break
                    time.sleep(0.05)
                if is_canceled():
                    return
            name = url.rstrip("/").split("/")[-1]
            if preset in ("mp3", "audio_best"):
                shutil.copy2(dl_src_a, out_dir / f"{name}.mp3")
            else:
                shutil.copy2(dl_src_v, out_dir / f"{name}.mp4")

        app.state.download_worker.set_runner(_mock_dl_runner)

        # Pre-seed 12 completed download history items (to test 10/page pagination -> 2 pages + Thumbnail view!)
        for i in range(1, 13):
            preset = "mp3" if i % 3 == 0 else ("2160p" if i % 4 == 0 else "1080p")
            app.state.download_worker.enqueue(
                owner_id=admin_id,
                url=f"https://example.com/demo/Demo_Clip_{i:02d}",
                preset=preset,
            )
        deadline = time.monotonic() + 25.0
        while time.monotonic() < deadline:
            st = app.state.download_worker.list_jobs_paginated(admin_id, limit=5, offset=0, status="history")
            if st["total_history"] >= 12 and st["active_count"] == 0:
                break
            time.sleep(0.1)

        port = _free_port()
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        t = threading.Thread(target=server.run, daemon=True)
        t.start()
        for _ in range(80):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.05)

        base_url = f"http://127.0.0.1:{port}"
        console_errors: list[str] = []

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True, executable_path="/usr/bin/google-chrome")
                context = browser.new_context(viewport={"width": 1440, "height": 900})
                page = context.new_page()
                page.on("pageerror", lambda err: console_errors.append(f"pageerror: {err}"))
                page.on("console", lambda msg: console_errors.append(f"console.{msg.type}: {msg.text}") if (msg.type == "error" and "401 (Unauthorized)" not in msg.text) else None)

                page.goto(base_url, wait_until="networkidle")
                page.fill("#loginUsername", "kaycee")
                page.fill("#loginPassword", "AdminPass123!")
                page.click('#loginForm button[type="submit"]')
                page.wait_for_selector("#mediaGrid .media-card", timeout=10000)
                page.wait_for_timeout(400)

                # 1. Library Search + Zoom Continuity
                page.fill("#searchInput", "Demo")
                page.wait_for_timeout(450)
                assert page.locator("#mediaGrid .media-card").count() >= 1
                # Trigger Shift+Wheel zoom on search results and verify row height updates cleanly
                h_before = page.evaluate("window.VP_GALLERY_ZOOM.getRowH()")
                page.evaluate("window.VP_GALLERY_ZOOM.setRowH(260)")
                page.wait_for_timeout(200)
                assert page.evaluate("window.VP_GALLERY_ZOOM.getRowH()") == 260
                page.screenshot(path=str(OUT_DIR / "01-library-search-zoom.png"))
                page.fill("#searchInput", "")
                page.evaluate(f"window.VP_GALLERY_ZOOM.setRowH({h_before})")
                page.wait_for_timeout(350)

                # 2. Topbar Low-Floor Quick Download Popover
                page.click("#quickDownloadBtn")
                page.wait_for_selector("#quickDownloadPopover:not([hidden])", timeout=4000)
                page.fill("#quickDlUrl", "https://www.youtube.com/watch?v=dQw4w9WgXcQ")
                page.wait_for_timeout(200)
                page.screenshot(path=str(OUT_DIR / "02-quick-download-popover.png"))
                # Click outside closes popover
                page.mouse.click(20, 20)
                page.wait_for_timeout(200)
                assert page.locator("#quickDownloadPopover").is_hidden()

                # 3. High-Ceiling Downloads Tab (9 presets, YT channel detection badge, expanded options, cookies, flags)
                page.click('.sidebar .nav-item[data-view="downloads"]')
                page.wait_for_selector("#downloadsView:not([hidden])", timeout=5000)
                page.fill("#dlTabUrl", "https://www.youtube.com/@demo_creator")
                page.wait_for_timeout(200)
                assert page.locator("#dlUrlDetectBadge").is_visible()
                assert "채널" in page.locator("#dlUrlDetectBadge").inner_text()
                page.click("#dlTabMoreToggle")
                page.wait_for_selector("#dlTabMorePanel:not([hidden])", timeout=4000)
                assert page.locator("#dlTabSmartPacing").is_checked()
                # Upload synthetic Netscape cookies.txt
                cookie_file = root / "cookies.txt"
                cookie_file.write_text("# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t1900000000\tSID\tdemo\n")
                page.set_input_files("#dlTabCookiesInput", str(cookie_file))
                page.wait_for_timeout(350)
                assert "암호화 보관 중" in page.locator("#dlTabCookiesStatus").inner_text()
                page.fill("#dlTabExtraFlags", "--limit-rate 5M --embed-chapters --sleep-requests 1")
                page.fill("#dlTabPrefix", "2026-강좌")
                page.wait_for_timeout(200)
                page.screenshot(path=str(OUT_DIR / "03-downloads-high-ceiling-options.png"))

                # 4. Downloads History in Thumbnail View + 10/page Pagination + Zoom Continuity
                page.click("#dlTabMoreToggle")  # collapse options to showcase history cleanly
                page.select_option("#dlPageSizeSelect", "10")
                page.wait_for_timeout(350)
                assert "1 / 2" in page.locator("#dlPageInfo").inner_text()
                page.click("#dlViewThumbBtn")
                page.wait_for_selector("#dlDoneList.is-thumb-grid .dl-thumb-card", timeout=5000)
                page.evaluate("window.VP_GALLERY_ZOOM.setRowH(210)")
                page.wait_for_timeout(300)
                page.screenshot(path=str(OUT_DIR / "04-downloads-thumbnail-pagination.png"))

                # 5. Left-Sidebar Taskbar Single Download Item + Floating Popover Right Next to Sidebar
                app.state.download_worker.enqueue(
                    owner_id=admin_id,
                    url="https://example.com/hold-active/Demo_4K_Trailer",
                    preset="2160p",
                )
                page.wait_for_timeout(600)
                page.click('.sidebar .nav-item[data-view="library"]')
                page.wait_for_selector('[data-download-batch="1"]', timeout=6000)
                page.click('[data-download-batch="1"]')
                page.wait_for_selector("#downloadQueuePopover:not([hidden])", timeout=4000)
                page.wait_for_timeout(250)
                # Confirm popover is anchored to the right of the sidebar
                pop_box = page.locator("#downloadQueuePopover").bounding_box()
                assert pop_box is not None and pop_box["x"] >= 180
                page.screenshot(path=str(OUT_DIR / "05-sidebar-taskbar-download-popover.png"))
                # Click outside closes download queue popover
                page.mouse.click(900, 100)
                page.wait_for_timeout(200)
                assert page.locator("#downloadQueuePopover").is_hidden()
                hold_active.set()

                # 6. Unified Quick Look MP3 Equalizer (inside existing #quickLookOverlay)
                page.fill("#searchInput", "Ambient Piano")
                page.wait_for_timeout(450)
                page.locator("#mediaGrid .media-card").first.click()
                page.wait_for_selector("#quickLookOverlay:not([hidden])", timeout=6000)
                page.wait_for_selector("#qlAudioCover:not([hidden])", timeout=6000)
                page.wait_for_selector("#qlAudioEqCanvas", timeout=4000)
                page.evaluate("document.getElementById('qlVideoEl').play().catch(() => {})")
                page.wait_for_timeout(550)
                page.screenshot(path=str(OUT_DIR / "06-quicklook-mp3-equalizer.png"))

                # 7. Minimize MP3 to Left-Sidebar Taskbar & Navigate to Downloads Tab
                page.click("#qlAudioMinimizeBtn")
                page.wait_for_selector("#miniAudioBar:not([hidden])", timeout=5000)
                assert page.locator("#quickLookOverlay").is_hidden()
                page.fill("#searchInput", "")
                page.click('.sidebar .nav-item[data-view="downloads"]')
                page.wait_for_timeout(450)
                assert page.locator("#miniAudioBar").is_visible()
                page.screenshot(path=str(OUT_DIR / "07-sidebar-minimized-mp3-equalizer.png"))

                # 8. Settings & Admin Panel (Quotas + Runtime Concurrency Tuning + System/Semantic)
                page.click("#adminNavBtn")
                page.wait_for_selector("#adminView:not([hidden])", timeout=5000)
                page.wait_for_timeout(450)
                page.fill("#adminConcGlobal", "4")
                page.fill("#adminConcPerUser", "2")
                page.fill("#adminConcIngest", "3")
                page.click("#adminConcSaveBtn")
                page.wait_for_timeout(350)
                page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                page.wait_for_timeout(200)
                page.screenshot(path=str(OUT_DIR / "08-settings-admin-concurrency-quotas.png"))

                # 9. Clickable v1.0.0 Version Badge -> Korean Patch Notes Modal
                page.click("#sidebarVersionBtn")
                page.wait_for_selector("#modalLayer:not([hidden]) .patch-notes-modal", timeout=5000)
                page.wait_for_timeout(250)
                assert "v1.0.0" in page.locator(".patch-notes-modal").inner_text()
                page.screenshot(path=str(OUT_DIR / "09-version-patch-notes-modal.png"))
                # Click outside closes modal
                page.mouse.click(20, 20)
                page.wait_for_timeout(200)
                assert page.locator("#modalLayer").is_hidden()

                # 10. Dark Theme Continuity across Library + Sidebar Taskbar
                page.click('.sidebar .nav-item[data-view="library"]')
                page.wait_for_timeout(350)
                page.evaluate('document.documentElement.setAttribute("data-theme", "dark")')
                page.wait_for_timeout(300)
                page.screenshot(path=str(OUT_DIR / "10-dark-theme-continuity.png"))

                browser.close()
        finally:
            server.should_exit = True
            t.join(timeout=5.0)

        if console_errors:
            raise AssertionError("Console/page errors during E2E:\n" + "\n".join(console_errors))
        print("E2E OK! Captured 10 crisp screenshots in", OUT_DIR)


if __name__ == "__main__":
    main()

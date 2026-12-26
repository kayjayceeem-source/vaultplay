"""KeepPlay v1.0.0 Playwright E2E verification & screenshot capture.

Runs completely offline with a mocked yt-dlp runner and captures 4 visual
verification screenshots in /workspace/vaultplay/artifacts-v100/.
"""

from __future__ import annotations

import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import uvicorn
from playwright.sync_api import sync_playwright

from app.auth import hash_password, utc_now_iso
from app.config import Settings
from app.db import db_conn, init_db
from app.main import create_app

ART_DIR = Path(__file__).resolve().parent.parent / "artifacts-v100"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_mp4(dst: Path, *, width: int = 480, height: int = 270, dur: float = 1.5, freq: int = 440) -> Path:
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"testsrc=size={width}x{height}:rate=24:duration={dur}",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={dur}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
            "-c:a", "aac", "-shortest", str(dst),
        ],
        check=True,
        timeout=30,
    )
    return dst


def _make_mp3(dst: Path, *, dur: float = 2.0, freq: int = 520) -> Path:
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={dur}",
            "-c:a", "libmp3lame", "-b:a", "192k", str(dst),
        ],
        check=True,
        timeout=30,
    )
    return dst


def _public_resolver(host: str, port: int, type: int = 0):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


def main() -> None:
    ART_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="kp-v100-e2e-") as tmp:
        root = Path(tmp)
        src_vid = _make_mp4(root / "clip_1080.mp4")
        src_mp3 = _make_mp3(root / "morning_piano.mp3")

        settings = Settings(
            db_path=root / "vaultplay.db",
            inbox_dir=root / "inbox",
            vault_dir=root / "vault",
            tmp_dir=root / ".tmp",
            cookie_secure=False,
            enable_worker=False,
            ytdlp_auto_update_interval_sec=0,
        )
        init_db(settings.db_path)
        with db_conn(settings.db_path) as con:
            con.execute(
                "INSERT INTO users (username, password_hash, is_admin, is_active, created_at) "
                "VALUES (?, ?, 1, 1, ?)",
                ("kaycee", hash_password("AdminPass123!"), utc_now_iso()),
            )
            con.execute(
                "INSERT INTO users (username, password_hash, is_admin, is_active, created_at) "
                "VALUES (?, ?, 0, 1, ?)",
                ("dad", hash_password("DadPass1234!"), utc_now_iso()),
            )
            con.execute(
                "INSERT INTO app_settings (key, value) VALUES ('storage_quota_default_mb', '102400')"
            )

        app = create_app(settings=settings, master_key=secrets.token_bytes(32))
        app.state.download_worker.set_url_resolver(_public_resolver)

        def _mock_runner(*, job_id, url, preset, options, out_dir, is_canceled, report_progress):
            report_progress(35.0, title="Sample Demo Track" if preset == "mp3" else "Sample Demo Clip", speed="9.2MiB/s", eta="00:01")
            time.sleep(0.25)
            if preset == "mp3":
                shutil.copy2(src_mp3, out_dir / "Morning Piano Demo.mp3")
            else:
                shutil.copy2(src_vid, out_dir / f"Demo Clip {preset}.mp4")
            report_progress(95.0)

        app.state.download_worker.set_runner(_mock_runner)

        port = _free_port()
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        base_url = f"http://127.0.0.1:{port}"
        for _ in range(50):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.1)

        console_errors: list[str] = []
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(executable_path="/usr/bin/google-chrome")
                ctx = browser.new_context(viewport={"width": 1360, "height": 860})
                page = ctx.new_page()
                page.on("pageerror", lambda err: console_errors.append(str(err)))

                page.goto(base_url, wait_until="networkidle")
                assert page.title() == "KeepPlay", f"Unexpected title: {page.title()}"
                page.fill("#loginUsername", "kaycee")
                page.fill("#loginPassword", "AdminPass123!")
                page.click("#loginSubmit")
                page.wait_for_selector("#appShell:not([hidden])", timeout=10000)

                # 1. Quick Download Popover
                page.click("#quickDownloadBtn")
                page.wait_for_selector("#quickDownloadPopover:not([hidden])", timeout=5000)
                page.fill("#quickDlUrl", "https://example.com/watch?v=demo1")
                page.click('#quickDownloadPopover [data-dl-preset="mp3"]')
                page.screenshot(path=str(ART_DIR / "01-keepplay-quick-download-popover.png"))

                # Click outside to verify click-outside dismissal, then reopen and submit MP3 download
                page.click("#viewTitle")
                page.wait_for_selector("#quickDownloadPopover[hidden]", state="attached", timeout=3000)

                page.click("#quickDownloadBtn")
                page.wait_for_selector("#quickDownloadPopover:not([hidden])", timeout=3000)
                page.fill("#quickDlUrl", "https://example.com/watch?v=demo1")
                page.click('#quickDownloadPopover [data-dl-preset="mp3"]')
                page.click("#quickDlStartBtn")

                # 2. Switch to Dedicated Downloads Tab, expand More Options, enqueue 1080p of SAME URL
                page.click('.sidebar .nav-item[data-view="downloads"]')
                page.wait_for_selector("#downloadsView:not([hidden])", timeout=5000)
                page.click("#dlTabMoreToggle")
                page.wait_for_selector("#dlTabMorePanel:not([hidden])", timeout=3000)
                page.fill("#dlTabUrl", "https://example.com/watch?v=demo1")
                page.click('#downloadsView [data-dl-preset="1080p"]')
                page.click("#dlTabStartBtn")
                page.wait_for_selector('#dlDoneList .dl-job-row.status-done', timeout=15000)
                time.sleep(0.8)
                page.screenshot(path=str(ART_DIR / "02-keepplay-download-tab-advanced.png"))

                # 3. Switch to Library, filter 음악, open MP3 in Quick Look
                page.click('.sidebar .nav-item[data-view="library"]')
                page.wait_for_selector("#libraryView:not([hidden])", timeout=5000)
                page.click('[data-filter-kind="audio"]')
                page.wait_for_selector(".media-card.is-audio", timeout=10000)
                page.click(".media-card.is-audio .media-thumb-wrap")
                page.wait_for_selector("#qlAudioCover:not([hidden])", timeout=5000)
                page.screenshot(path=str(ART_DIR / "03-keepplay-mp3-library-and-player.png"))
                page.keyboard.press("Escape")
                page.wait_for_selector("#quickLookOverlay[hidden]", state="attached", timeout=5000)

                # 4. Switch to Admin Settings view
                page.click("#adminNavBtn")
                page.wait_for_selector("#adminView:not([hidden])", timeout=5000)
                page.wait_for_selector(".admin-user-row", timeout=5000)
                page.screenshot(path=str(ART_DIR / "04-keepplay-admin-quotas-and-ytdlp.png"))

                # Verify logout clears admin nav & quota box cleanly
                page.click("#logoutBtn")
                page.wait_for_selector("#loginView:not([hidden])", timeout=5000)
                assert page.locator("#adminNavBtn").is_hidden()

                browser.close()
        finally:
            server.should_exit = True
            thread.join(timeout=5)

        assert not console_errors, f"Page errors: {console_errors}"
        print("E2E_ALL_PASSED: 4 screenshots captured in", ART_DIR)


if __name__ == "__main__":
    main()

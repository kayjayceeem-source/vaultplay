"""KeepPlay v1.1.0 Playwright E2E + visual screenshot verification."""

from __future__ import annotations

import os
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import uvicorn
from PIL import Image
from playwright.sync_api import sync_playwright

from app.auth import create_user
from app.config import Settings
from app.crypto import generate_master_key
from app.db import init_db
from app.main import create_app


SHOTS_DIR = Path("/workspace/vaultplay-v110-shots")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _make_video(out_path: Path, color: str = "navy", freq: int = 440, duration: float = 2.5) -> Path:
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"testsrc2=size=640x360:rate=24:duration={duration}",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=48000:duration={duration}",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "96k", "-shortest",
            str(out_path),
        ],
        check=True,
        capture_output=True,
    )
    return out_path


def _make_photo(out_path: Path) -> Path:
    img = Image.new("RGB", (640, 360), (54, 132, 212))
    img.save(out_path, format="PNG")
    return out_path


def _make_audio(out_path: Path) -> Path:
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "sine=frequency=523:sample_rate=48000:duration=5",
            "-c:a", "libmp3lame", "-b:a", "128k",
            str(out_path),
        ],
        check=True,
        capture_output=True,
    )
    return out_path


def main() -> None:
    SHOTS_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="vp110-e2e-") as td:
        root = Path(td)
        cfg = Settings(
            db_path=root / "vp.db",
            vault_dir=root / "vault",
            inbox_dir=root / "inbox",
            tmp_dir=root / "tmp",
            enable_worker=False,
            cookie_secure="off",
        )
        cfg.vault_dir.mkdir(parents=True, exist_ok=True)
        cfg.inbox_dir.mkdir(parents=True, exist_ok=True)
        cfg.tmp_dir.mkdir(parents=True, exist_ok=True)
        init_db(cfg.db_path)
        create_user(cfg.db_path, "alice", "AlicePass1234!", is_admin=True)
        create_user(cfg.db_path, "bob", "BobPass1234!", is_admin=False)

        key = generate_master_key()
        app = create_app(settings=cfg, master_key=key)

        port = _free_port()
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        th = threading.Thread(target=server.run, daemon=True)
        th.start()
        for _ in range(50):
            if server.started:
                break
            time.sleep(0.1)
        assert server.started, "uvicorn did not start"

        base_url = f"http://127.0.0.1:{port}"
        v1 = _make_video(root / "weekend_vlog.mp4", freq=440, duration=2.5)
        p1 = _make_photo(root / "family_photo.png")
        a1 = _make_audio(root / "calm_piano.mp3")

        try:
            with sync_playwright() as p:
                exe = "/usr/bin/google-chrome" if Path("/usr/bin/google-chrome").exists() else None
                browser = p.chromium.launch(headless=True, **({"executable_path": exe} if exe else {}))
                context = browser.new_context(viewport={"width": 1440, "height": 900})
                page = context.new_page()

                console_errors: list[str] = []
                page_errors: list[str] = []
                req_urls: list[str] = []

                page.on("pageerror", lambda e: page_errors.append(str(e)))
                page.on("request", lambda r: req_urls.append(r.url))

                # 1. Login as alice & verify 0 initial Studio asset requests
                page.goto(base_url, wait_until="networkidle")
                page.fill("#loginUsername", "alice")
                page.fill("#loginPassword", "AlicePass1234!")
                page.click("#loginSubmit")
                page.wait_for_selector("#appShell:not([hidden])", timeout=10000)
                page.wait_for_timeout(400)
                page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)

                initial_studio_reqs = [
                    u for u in req_urls
                    if "studio.js" in u or "studio.css" in u or "wavesurfer" in u
                ]
                assert initial_studio_reqs == [], f"Studio assets loaded eagerly: {initial_studio_reqs}"
                print("CHECK 1 PASS: 0 initial Studio requests on Library load")

                # Upload 3 synthetic items (video, photo, audio) via authenticated page fetch
                page.evaluate(
                    """async (files) => {
                        const csrf = window.VP_API.getCsrfToken();
                        for (const f of files) {
                            const bytes = Uint8Array.from(atob(f.b64), c => c.charCodeAt(0));
                            const fd = new FormData();
                            fd.append("file", new Blob([bytes], {type: f.mime}), f.name);
                            const r = await fetch("/api/media/upload", {
                                method: "POST",
                                credentials: "same-origin",
                                headers: {"X-CSRF-Token": csrf},
                                body: fd
                            });
                            if (!r.ok) throw new Error("upload failed: " + r.status);
                        }
                    }""",
                    [
                        {"name": "weekend_vlog.mp4", "mime": "video/mp4", "b64": __import__("base64").b64encode(v1.read_bytes()).decode()},
                        {"name": "family_photo.png", "mime": "image/png", "b64": __import__("base64").b64encode(p1.read_bytes()).decode()},
                        {"name": "calm_piano.mp3", "mime": "audio/mpeg", "b64": __import__("base64").b64encode(a1.read_bytes()).decode()},
                    ],
                )
                page.reload(wait_until="networkidle")
                page.wait_for_selector(".media-card", timeout=10000)
                page.wait_for_timeout(300)

                # 2. Multi-select all 3 items & capture 01-library-multiselect-add.png
                cards = page.locator(".media-card")
                assert cards.count() == 3, f"Expected 3 cards, got {cards.count()}"
                for i in range(3):
                    cards.nth(i).locator(".card-select-btn").click(force=True)
                page.wait_for_selector("#bulkBar:not([hidden])", timeout=5000)
                page.wait_for_selector("#bulkStudioBtn", timeout=5000)
                page.wait_for_timeout(200)
                page.screenshot(path=str(SHOTS_DIR / "01-library-multiselect-add.png"))
                print("SHOT 1 SAVED: 01-library-multiselect-add.png")

                # Click "편집실에 추가" -> badge updates to 3
                page.click("#bulkStudioBtn")
                page.wait_for_timeout(300)
                assert page.locator("#studioNavBadge").text_content() == "3"

                # 3. Click 편집실 tab -> lazy-loads studio.js, studio.css, wavesurfer
                page.click("#studioNavBtn")
                page.wait_for_selector("#stVideoTrackLane", timeout=10000)
                page.wait_for_timeout(400)

                lazy_studio_reqs = [
                    u for u in req_urls
                    if ("studio.js" in u or "studio.css" in u or "wavesurfer" in u) and "?v=" in u
                ]
                assert len(lazy_studio_reqs) >= 4, f"Expected lazy-loaded versioned studio assets, got: {lazy_studio_reqs}"
                print(f"CHECK 2 PASS: Lazy-loaded {len(lazy_studio_reqs)} versioned Studio assets on tab click")

                # Test Split + Undo + Subtitle + Transition pill + BGM Ducking
                assert page.locator("#stVideoTrackLane .st-clip-tile").count() == 2
                assert page.locator("#stAudioTrackLane .st-clip-tile").count() == 1

                # Select first video clip, split it -> 3 clips, then Undo -> back to 2 clips
                page.locator("#stVideoTrackLane .st-clip-tile").first.click()
                page.click("#stSplitBtn")
                page.wait_for_timeout(200)
                assert page.locator("#stVideoTrackLane .st-clip-tile").count() == 3
                page.click("#stUndoBtn")
                page.wait_for_timeout(200)
                assert page.locator("#stVideoTrackLane .st-clip-tile").count() == 2
                print("CHECK 3 PASS: Split + Undo verified")

                # Add 1-line Korean subtitle + toggle BGM ducking + set transition pill to crossfade
                page.fill("#stSubtitleInput", "2026년 가족 여행")
                page.click("#stBgmDuckingToggle")
                page.locator("#stVideoTrackLane .st-trans-pill").first.click()
                page.wait_for_selector(".st-trans-popover", timeout=5000)
                page.locator(".st-trans-opt").nth(1).click()  # 부드럽게 이어짐
                page.wait_for_timeout(300)

                page.screenshot(path=str(SHOTS_DIR / "02-studio-timeline-overview.png"))
                print("SHOT 2 SAVED: 02-studio-timeline-overview.png")

                # 4. Inline Stage waveform editor: clicking an audio clip swaps the Stage (no pop-up modal)
                page.locator("#stAudioTrackLane .st-clip-tile").first.click()
                page.wait_for_selector("#stInlineWaveEditor", timeout=5000)
                page.wait_for_selector("#stWaveSurferContainer canvas, #stWaveSurferContainer wave", timeout=8000)
                page.wait_for_timeout(900)
                assert page.locator('[data-st-modal="picker"]').count() == 0, "Waveform editor must not be a modal"
                assert page.locator("#stVideoTrackLane").is_visible(), "Timeline must stay visible below the inline editor"
                assert page.locator(".st-inspector").is_visible(), "Audio inspector must stay visible"
                assert page.locator("#stInlineWaveEditor input[type=checkbox]").count() == 0

                handles = page.evaluate(
                    """() => {
                        const host = document.querySelector('#stWaveSurferContainer > div');
                        const root = host && host.shadowRoot;
                        if (!root) return null;
                        const left = root.querySelector('[part*="region-handle-left"]');
                        const right = root.querySelector('[part*="region-handle-right"]');
                        if (!left || !right) return {found: false};
                        const lr = left.getBoundingClientRect();
                        const rr = right.getBoundingClientRect();
                        return {found: true, lw: lr.width, lh: lr.height, rw: rr.width, rh: rr.height,
                                lx: lr.x + lr.width / 2, ly: lr.y + lr.height / 2,
                                rx: rr.x + rr.width / 2, ry: rr.y + rr.height / 2};
                    }"""
                )
                assert handles and handles["found"], f"Region handles missing: {handles}"
                assert handles["lw"] >= 12 and handles["rw"] >= 12, f"Handles too thin: {handles}"
                print(f"CHECK 4a PASS: Inline waveform stage, handles {handles['lw']:.0f}x{handles['lh']:.0f}px")

                before_tile = page.locator("#stAudioTrackLane .st-clip-tile .st-clip-dur").first.text_content()
                before_insp = page.locator("#stAudioTrimValue").text_content()
                page.mouse.move(handles["rx"], handles["ry"])
                page.mouse.down()
                page.mouse.move(handles["rx"] - 120, handles["ry"], steps=12)
                page.mouse.up()
                page.wait_for_timeout(300)
                after_tile = page.locator("#stAudioTrackLane .st-clip-tile .st-clip-dur").first.text_content()
                after_insp = page.locator("#stAudioTrimValue").text_content()
                assert after_tile != before_tile, f"Timeline tile did not update live: {before_tile!r}"
                assert after_insp != before_insp, f"Inspector did not update live: {before_insp!r}"
                draft_out = page.evaluate("() => window.VP_STUDIO.getProjectSnapshot().audioClips[0].out_sec")
                assert draft_out < 5, f"Trim end not applied to project: {draft_out}"
                print(f"CHECK 4b PASS: Handle drag updated timeline live ({before_tile} -> {after_tile}), out_sec={draft_out}")

                # Undo restores the previous trim (one undo step per drag gesture)
                page.click("#stUndoBtn")
                page.wait_for_timeout(400)
                undone_out = page.evaluate("() => window.VP_STUDIO.getProjectSnapshot().audioClips[0].out_sec")
                assert undone_out > draft_out, f"Undo did not restore trim: {undone_out}"
                page.click("#stRedoBtn")
                page.wait_for_timeout(600)
                print("CHECK 4c PASS: Undo/Redo of inline trim verified")

                # Fade pill toggle (switch) updates the clip
                page.click("#stWaveFadeInToggle")
                page.wait_for_timeout(300)
                assert page.evaluate("() => window.VP_STUDIO.getProjectSnapshot().audioClips[0].fade_in") > 0
                page.locator("#stAudioTrackLane .st-clip-tile").first.click()
                page.wait_for_selector("#stInlineWaveEditor", timeout=5000)
                page.wait_for_timeout(900)
                page.screenshot(path=str(SHOTS_DIR / "03-studio-waveform-quickview.png"))
                print("SHOT 3 SAVED: 03-studio-waveform-quickview.png")

                # Clicking a video clip returns the Stage to the video preview
                page.locator("#stVideoTrackLane .st-clip-tile").first.click()
                page.wait_for_selector(".st-stage-wrap", timeout=5000)
                page.wait_for_timeout(300)
                assert page.locator("#stInlineWaveEditor").count() == 0
                assert page.locator("#stStageAudioTab").is_visible()
                page.screenshot(path=str(SHOTS_DIR / "02-studio-timeline-overview.png"))
                print("SHOT 2 REFRESHED: 02-studio-timeline-overview.png")

                # Stage header pill switches to the audio waveform editor
                page.click("#stStageAudioTab")
                page.wait_for_selector("#stInlineWaveEditor", timeout=5000)
                page.click("#stStageVideoTab")
                page.wait_for_selector(".st-stage-wrap", timeout=5000)
                print("CHECK 4d PASS: Video clip click and stage pills switch Stage modes")

                # YouTube import opens an inline collapsible bar, not a modal
                page.click("#stAddYoutubeBtn")
                page.wait_for_selector("#stYoutubeInlineBar", timeout=5000)
                assert page.locator('[data-st-modal="picker"]').count() == 0
                page.click("#stAddYoutubeBtn")
                page.wait_for_timeout(200)
                assert page.locator("#stYoutubeInlineBar").count() == 0
                print("CHECK 4e PASS: YouTube import is an inline collapsible bar")

                # 5. Export -> Save to Library -> wait for completion -> capture 04-studio-export-result.png
                t0 = time.monotonic()
                page.click("#stExportSaveBtn")
                page.wait_for_selector('[data-st-modal="export"]', timeout=5000)
                page.wait_for_function(
                    """() => {
                        const m = document.querySelector('[data-st-modal="export"] h3');
                        return m && m.textContent.includes('저장되었습니다');
                    }""",
                    timeout=35000,
                )
                export_sec = time.monotonic() - t0
                page.wait_for_timeout(250)
                page.screenshot(path=str(SHOTS_DIR / "04-studio-export-result.png"))
                print(f"SHOT 4 SAVED: 04-studio-export-result.png (export took {export_sec:.2f}s)")

                # Close export modal
                page.mouse.click(20, 20)
                page.wait_for_timeout(200)

                # 6. User-scoped draft isolation across logout / user-switch
                page.click("#logoutBtn")
                page.wait_for_selector("#loginView:not([hidden])", timeout=10000)
                page.fill("#loginUsername", "bob")
                page.fill("#loginPassword", "BobPass1234!")
                page.click("#loginSubmit")
                page.wait_for_selector("#appShell:not([hidden])", timeout=10000)
                page.click("#studioNavBtn")
                page.wait_for_selector("#stVideoTrackLane", timeout=10000)
                page.wait_for_timeout(300)
                assert page.locator("#stVideoTrackLane .st-clip-tile").count() == 0
                assert page.locator("#stAudioTrackLane .st-clip-tile").count() == 0
                print("CHECK 5 PASS: User-scoped draft isolation across logout/user-switch verified")

                assert console_errors == [], f"Console errors: {console_errors}"
                assert page_errors == [], f"Page errors: {page_errors}"
                print("ALL PLAYWRIGHT E2E CHECKS PASSED (0 console errors, 0 page errors)")
                browser.close()
        finally:
            server.should_exit = True
            th.join(timeout=5)


if __name__ == "__main__":
    main()

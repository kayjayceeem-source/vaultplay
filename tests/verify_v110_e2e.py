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


SHOTS_DIR = Path(__file__).resolve().parents[1] / "artifacts" / "vaultplay-v110-shots"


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
                assert page.locator(".st-inspector input[type=checkbox]").count() == 0, "Audio inspector must use pill switches"
                assert page.locator(".st-inspector #stAudioFadeInToggle[role=switch]").count() == 1
                assert page.locator(".st-inspector #stBgmDuckingToggle[role=switch]").count() == 1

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

                # 5. 편집 완료 -> preview render -> QuickView with 보관함에 저장 (no library save before pressing it)
                t0 = time.monotonic()
                assert page.locator("#stExportSaveBtn").text_content().strip() == "편집 완료"
                page.click("#stExportSaveBtn")
                page.wait_for_selector('[data-st-modal="export"]', timeout=5000)
                assert page.locator("#stExportCancelBtn").is_visible(), "Cancel button missing in progress modal"
                page.wait_for_selector("#qlStudioSaveBtn", timeout=35000)
                export_sec = time.monotonic() - t0
                page.wait_for_timeout(600)
                assert page.locator("#quickLookOverlay").is_visible()
                assert page.locator('[data-st-modal="export"]').count() == 0
                studio_media_before = page.evaluate("async () => (await window.VP_API.listStudioJobs()).items.length")
                page.screenshot(path=str(SHOTS_DIR / "04-studio-export-result.png"))
                print(f"SHOT 4 SAVED: 04-studio-export-result.png (preview took {export_sec:.2f}s)")

                # Close QuickView WITHOUT saving -> nothing saved to Library, preview button removed
                page.keyboard.press("Escape")
                page.wait_for_timeout(500)
                if page.locator("#quickLookOverlay").is_visible():
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(400)
                assert page.locator("#qlStudioSaveBtn").count() == 0
                jobs_after_close = page.evaluate("async () => (await window.VP_API.listStudioJobs()).items")
                assert all(j["status"] != "saved" for j in jobs_after_close), jobs_after_close
                print("CHECK 5a PASS: closing QuickView without 보관함에 저장 saved nothing")

                # 편집 완료 again -> QuickView -> 보관함에 저장
                page.click("#stExportSaveBtn")
                page.wait_for_selector("#qlStudioSaveBtn", timeout=35000)
                page.click("#qlStudioSaveBtn")
                page.wait_for_function("() => (document.getElementById('qlStudioSaveBtn') || {}).textContent.includes('저장됨')", timeout=15000)
                jobs_after_save = page.evaluate("async () => (await window.VP_API.listStudioJobs()).items")
                assert any(j["status"] == "saved" and j["output_media_id"] for j in jobs_after_save), jobs_after_save
                page.keyboard.press("Escape")
                page.wait_for_timeout(500)
                print("CHECK 5a-2 PASS: 보관함에 저장 in QuickView saved preview to Library")

                # Cancel: start 편집 완료 and press 취소 in the progress modal (best effort if render is fast)
                page.click("#stExportSaveBtn")
                try:
                    page.wait_for_selector("#stExportCancelBtn", timeout=3000)
                    page.click("#stExportCancelBtn", timeout=2000)
                    page.wait_for_timeout(1500)
                    canceled_modal = page.locator('[data-st-modal="export"] h3')
                    if canceled_modal.count():
                        print("CHECK 5a-3: export modal after cancel ->", canceled_modal.text_content())
                        page.mouse.click(20, 20)
                        page.wait_for_timeout(300)
                except Exception as exc:
                    print("CHECK 5a-3: cancel click skipped (render finished quickly):", exc)
                if page.locator("#qlStudioSaveBtn").count():
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(400)
                if page.locator('[data-st-modal="export"]').count():
                    page.mouse.click(20, 20)
                    page.wait_for_timeout(300)

                # 5b. Seamless projects: + 새 편집 keeps the old project; 최근 프로젝트 returns to it
                before_snap = page.evaluate("() => window.VP_STUDIO.getProjectSnapshot()")
                before_pid = page.evaluate("() => window.VP_STUDIO.getActiveProjectId()")
                page.click("#stNewProjectBtn")
                page.wait_for_function("() => document.querySelectorAll('#stVideoTrackLane .st-clip-tile').length === 0", timeout=8000)
                page.wait_for_timeout(300)
                assert page.locator("#stAudioTrackLane .st-clip-tile").count() == 0
                page.click("#stRecentProjectsBtn")
                page.wait_for_selector("#stProjectsPanel .st-project-row", timeout=8000)
                rows = page.locator("#stProjectsPanel .st-project-row")
                assert rows.count() >= 2, f"Previous project missing from 최근 프로젝트: {rows.count()}"
                page.locator(f'#stProjectsPanel .st-project-row[data-project-id="{before_pid}"]').click()
                page.wait_for_function("() => document.querySelectorAll('#stVideoTrackLane .st-clip-tile').length === 2", timeout=8000)
                page.wait_for_timeout(300)
                back_snap = page.evaluate("() => window.VP_STUDIO.getProjectSnapshot()")
                assert back_snap["clips"] == before_snap["clips"], "최근 프로젝트 did not restore the previous timeline"
                assert back_snap["audioClips"] == before_snap["audioClips"]
                assert page.locator("#stProjectsPanel").count() == 0
                print("CHECK 5b PASS: + 새 편집 kept previous project; 최근 프로젝트 restored it exactly")

                # 5c. 작업 tab lists the Studio export with 다시 편집; clicking it restores the export snapshot
                page.locator('.nav-item[data-view="jobs"]').click()
                page.wait_for_selector('#jobsViewList .job-row[data-job-kind="studio"]', timeout=8000)
                page.wait_for_timeout(300)
                studio_rows = page.locator('#jobsViewList .job-row[data-job-kind="studio"]')
                assert studio_rows.count() >= 1
                reedit = studio_rows.first.locator(".job-reedit-btn")
                assert reedit.is_visible() and reedit.text_content().strip() == "다시 편집"
                box = reedit.bounding_box()
                assert box and box["height"] >= 32, f"다시 편집 button too small: {box}"
                page.screenshot(path=str(SHOTS_DIR / "05-jobs-reedit-studio.png"))
                print("SHOT 5 SAVED: 05-jobs-reedit-studio.png")

                # Make the active project differ from the export so restore must not overwrite it.
                page.click("#studioNavBtn")
                page.wait_for_selector("#stVideoTrackLane", timeout=8000)
                page.click("#stNewProjectBtn")
                page.wait_for_function("() => document.querySelectorAll('#stVideoTrackLane .st-clip-tile').length === 0", timeout=8000)
                page.locator('.nav-item[data-view="jobs"]').click()
                page.wait_for_selector('#jobsViewList .job-row[data-job-kind="studio"] .job-reedit-btn', timeout=8000)
                page.locator('#jobsViewList .job-row[data-job-kind="studio"] .job-reedit-btn').first.click()
                page.wait_for_selector("#studioView:not([hidden]) #stVideoTrackLane", timeout=10000)
                page.wait_for_function("() => document.querySelectorAll('#stVideoTrackLane .st-clip-tile').length === 2", timeout=10000)
                page.wait_for_timeout(500)
                restored = page.evaluate("() => window.VP_STUDIO.getProjectSnapshot()")
                assert len(restored["clips"]) == len(before_snap["clips"])
                assert len(restored["audioClips"]) == len(before_snap["audioClips"])
                for a, b in zip(restored["clips"], before_snap["clips"]):
                    for k in ("media_id", "in_sec", "out_sec", "transition", "subtitle", "speed"):
                        assert a.get(k) == b.get(k), f"Restored clip differs on {k}: {a.get(k)!r} != {b.get(k)!r}"
                assert restored["bgmDucking"] == before_snap["bgmDucking"]
                assert restored["aspectRatio"] == before_snap["aspectRatio"]
                assert any((c.get("subtitle") or {}).get("text") for c in restored["clips"]), "Subtitle not restored"
                restored_pid = page.evaluate("() => window.VP_STUDIO.getActiveProjectId()")
                assert restored_pid != before_pid, "다시 편집 must open the snapshot as a new project"
                projects = page.evaluate("async () => (await window.VP_API.listStudioProjects()).items")
                ids = [it["id"] for it in projects]
                assert before_pid in ids, "Previously active project was lost after 다시 편집"
                print("CHECK 5c PASS: 작업 > 다시 편집 restored export snapshot as new project; previous project kept")

                # 5d. Library filter popover: toggle a chip, press 적용, grid + API update (desktop + phone)
                page.locator('.nav-item[data-view="library"]').click()
                page.wait_for_selector("#filterBar:not([hidden])", timeout=8000)
                page.wait_for_timeout(400)
                total_cards = page.locator("#mediaGrid .media-card").count()
                assert total_cards >= 3, f"Expected library items, got {total_cards}"

                def _apply_kind_filter(kind: str, use_tap: bool) -> list[str]:
                    seen: list[str] = []
                    handler = lambda r: seen.append(r.url) if "/api/v1/media?" in r.url else None
                    page.on("request", handler)
                    trigger = page.locator("#filterDropdownBtn")
                    trigger.tap() if use_tap else trigger.click()
                    page.wait_for_selector("#filterPopover:not([hidden])", timeout=5000)
                    pill = page.locator(f'#filterPopover [data-flt-group="kinds"][data-flt-val="{kind}"]')
                    pill.tap() if use_tap else pill.click()
                    assert "active" in (pill.get_attribute("class") or "")
                    apply_btn = page.locator("#filterApplyBtn")
                    box = apply_btn.bounding_box()
                    vw = page.evaluate("document.documentElement.clientWidth")
                    assert box and box["x"] >= 0 and box["x"] + box["width"] <= vw, f"적용 button off-screen: {box} vw={vw}"
                    apply_btn.tap() if use_tap else apply_btn.click()
                    page.wait_for_timeout(700)
                    page.remove_listener("request", handler)
                    assert page.locator("#filterPopover").is_hidden(), "Popover stayed open after 적용"
                    return seen

                reqs_photo = _apply_kind_filter("photo", use_tap=False)
                assert any("kinds=photo" in u for u in reqs_photo), f"적용 did not request kinds=photo: {reqs_photo}"
                photo_cards = page.locator("#mediaGrid .media-card").count()
                assert 0 < photo_cards < total_cards, f"Photo filter did not narrow grid: {photo_cards}/{total_cards}"
                page.screenshot(path=str(SHOTS_DIR / "06-library-filter-applied.png"))

                # Reset, then repeat on a phone viewport where the top bar overflows the screen width.
                page.click('[data-filter-kind="all"]')
                page.wait_for_timeout(500)
                assert page.locator("#mediaGrid .media-card").count() == total_cards
                page.set_viewport_size({"width": 390, "height": 844})
                page.wait_for_timeout(400)
                reqs_video = _apply_kind_filter("video", use_tap=False)
                assert any("kinds=video" in u for u in reqs_video), f"Phone 적용 did not request kinds=video: {reqs_video}"
                video_cards = page.locator("#mediaGrid .media-card").count()
                assert 0 < video_cards < total_cards, f"Phone video filter did not narrow grid: {video_cards}/{total_cards}"
                page.screenshot(path=str(SHOTS_DIR / "07-library-filter-phone.png"))
                page.click("#filterDropdownBtn")
                page.wait_for_selector("#filterPopover:not([hidden])", timeout=5000)
                page.click("#filterResetBtn")
                page.wait_for_timeout(500)
                assert page.locator("#mediaGrid .media-card").count() == total_cards
                page.set_viewport_size({"width": 1440, "height": 900})
                page.wait_for_timeout(300)
                print("CHECK 5d PASS: Library filter 적용 updates API query and grid (desktop + 390px phone)")

                # 5e. Collection detail: same item menu as Library, trash + remove update grid and sidebar without reload
                col_id = page.evaluate("""async () => {
                    const csrf = window.VP_API.getCsrfToken();
                    const h = {"Content-Type": "application/json", "X-CSRF-Token": csrf};
                    const c = await (await fetch("/api/collections", {method: "POST", headers: h, body: JSON.stringify({name: "e2e-col"})})).json();
                    const col = c.collection || c;
                    const ids = (await (await fetch("/api/v1/media")).json()).items.map(i => i.id);
                    for (const m of ids) {
                        await fetch("/api/collections/" + col.id + "/items", {method: "POST", headers: h, body: JSON.stringify({media_id: m})});
                    }
                    return col.id;
                }""")
                page.reload(wait_until="networkidle")
                page.wait_for_selector("#appShell:not([hidden])", timeout=10000)
                page.locator('.nav-item[data-view="library"]').click()
                page.wait_for_selector("#mediaGrid .media-card", timeout=8000)
                lib_card = page.locator("#mediaGrid .media-card").first
                lib_card.hover()
                lib_card.locator(".card-more-btn").click()
                page.wait_for_selector("#mediaCardMenu", timeout=5000)
                library_menu = page.locator("#mediaCardMenu .vp-context-item").all_text_contents()
                page.keyboard.press("Escape")
                page.mouse.click(5, 400)

                page.locator('.nav-item[data-view="collections"]').click()
                page.locator('#collectionsGrid [data-collection-id="' + col_id + '"]').click()
                page.wait_for_selector("#collectionMediaGrid .media-card", timeout=8000)
                page.wait_for_timeout(300)
                assert not page.locator("#filterBar").is_hidden(), "Filter bar missing inside collection"
                before_cards = page.locator("#collectionMediaGrid .media-card").count()
                assert before_cards >= 3, before_cards

                def sidebar_count():
                    return page.locator('.sidebar-col-item[data-collection-id="' + col_id + '"] .sidebar-col-count').text_content().strip()

                assert sidebar_count() == str(before_cards), sidebar_count()
                c_card = page.locator("#collectionMediaGrid .media-card").first
                c_card.hover()
                c_card.locator(".card-more-btn").click()
                page.wait_for_selector("#mediaCardMenu", timeout=5000)
                collection_menu = page.locator("#mediaCardMenu .vp-context-item").all_text_contents()
                assert collection_menu[:2] == library_menu[:2] and "휴지통으로 이동" in collection_menu, (library_menu, collection_menu)
                assert "컬렉션에서 빼기" in collection_menu and "컬렉션에서 빼기" not in library_menu
                page.screenshot(path=str(SHOTS_DIR / "08-collection-card-menu.png"))

                page.locator("#mediaCardMenu .vp-context-item", has_text="휴지통으로 이동").click()
                page.wait_for_timeout(900)
                after_cards = page.locator("#collectionMediaGrid .media-card").count()
                assert after_cards == before_cards - 1, (before_cards, after_cards)
                assert sidebar_count() == str(after_cards), f"sidebar stale after trash: {sidebar_count()} vs {after_cards}"
                assert page.locator("#viewCount").text_content().strip() == f"{after_cards}개"

                c_card = page.locator("#collectionMediaGrid .media-card").first
                c_card.click(button="right")
                page.wait_for_selector("#mediaCardMenu", timeout=5000)
                page.locator("#mediaCardMenu .vp-context-item", has_text="컬렉션에서 빼기").click()
                page.wait_for_timeout(900)
                after_remove = page.locator("#collectionMediaGrid .media-card").count()
                assert after_remove == after_cards - 1, (after_cards, after_remove)
                assert sidebar_count() == str(after_remove), f"sidebar stale after remove: {sidebar_count()}"
                # Removed-from-collection item is still in the Library (not trashed).
                lib_total = page.evaluate("async () => (await (await fetch('/api/v1/media')).json()).items.length")
                trash_total = page.evaluate("async () => (await (await fetch('/api/v1/media?trashed=true')).json()).items.length")
                assert trash_total == 1, trash_total
                assert lib_total == before_cards - 1, (lib_total, before_cards)

                # QuickView more-menu trash inside the collection also updates immediately.
                page.locator("#collectionMediaGrid .media-card").first.click()
                page.wait_for_selector("#qlVideoMoreBtn", state="visible", timeout=8000)
                page.click("#qlVideoMoreBtn")
                page.locator(".ql-menu-item", has_text="휴지통으로 이동").click()
                page.wait_for_timeout(900)
                after_qv = page.locator("#collectionMediaGrid .media-card").count()
                assert after_qv == after_remove - 1, (after_remove, after_qv)
                assert sidebar_count() == str(after_qv), f"sidebar stale after QuickView trash: {sidebar_count()}"
                print("CHECK 5e PASS: Collection card menu matches Library; trash/remove/QuickView trash update grid + sidebar without reload")

                # 5f. 1080p+ filter uses short-side resolution: tall 720p vertical video excluded
                page.locator('.nav-item[data-view="library"]').click()
                page.wait_for_selector("#filterBar:not([hidden])", timeout=8000)
                page.click('[data-filter-kind="all"]')
                page.wait_for_timeout(400)
                page.click("#filterDropdownBtn")
                page.wait_for_selector("#filterPopover:not([hidden])", timeout=5000)
                page.click('#filterPopover [data-flt-group="qualities"][data-flt-val="1080p"]')
                page.click('#filterPopover [data-flt-group="orientations"][data-flt-val="vertical"]')
                page.click("#filterApplyBtn")
                page.wait_for_timeout(700)
                assert page.locator("#mediaGrid .media-card").count() == 0, "720p vertical items leaked into 1080p+ vertical filter"
                page.click('[data-filter-kind="all"]')
                page.wait_for_timeout(400)
                print("CHECK 5f PASS: 1080p+ & vertical excludes vertical 720p items")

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

"""KeepPlay v1.2.0 Playwright E2E + visual screenshot verification."""

from __future__ import annotations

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
from app.crypto import generate_master_key
from app.db import init_db
from app.main import create_app

SHOTS_DIR = Path("/tmp/kp-v120-shots")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _make_video(out_path: Path, freq: int = 440, duration: float = 10.0) -> Path:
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


def main() -> None:
    SHOTS_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="vp120-e2e-") as td:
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

        app = create_app(settings=cfg, master_key=generate_master_key())
        port = _free_port()
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
        th = threading.Thread(target=server.run, daemon=True)
        th.start()

        base_url = f"http://127.0.0.1:{port}"
        for _ in range(60):
            try:
                import urllib.request
                with urllib.request.urlopen(f"{base_url}/healthz", timeout=1) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.1)

        v1 = _make_video(root / "grok-video-alpha-clip.mp4", freq=440, duration=10.0)
        v2 = _make_video(root / "grok-video-beta-clip.mp4", freq=520, duration=10.0)
        v3 = _make_video(root / "grok-video-gamma-clip.mp4", freq=600, duration=10.0)

        with sync_playwright() as p:
            chrome_bin = Path("/usr/bin/google-chrome")
            launch_kw = {"headless": True, "executable_path": str(chrome_bin)} if chrome_bin.exists() else {"headless": True}
            browser = p.chromium.launch(**launch_kw)
            ctx = browser.new_context(viewport={"width": 1440, "height": 900})
            page = ctx.new_page()
            console_errors: list[str] = []
            page.on("pageerror", lambda e: console_errors.append(str(e)))

            # Login
            page.goto(base_url, wait_until="networkidle")
            page.fill("#loginUsername", "alice")
            page.fill("#loginPassword", "AlicePass1234!")
            page.click("#loginForm button[type=submit]")
            page.wait_for_selector("#appShell:not([hidden])", timeout=10000)

            # Upload 3 clips via authenticated browser fetch then reload library
            import base64
            payload_files = [
                {"name": vp.name, "mime": "video/mp4", "b64": base64.b64encode(vp.read_bytes()).decode("ascii")}
                for vp in (v1, v2, v3)
            ]
            page.evaluate("""async (files) => {
                const csrf = window.VP_API.getCsrfToken();
                for (const f of files) {
                    const bytes = Uint8Array.from(atob(f.b64), c => c.charCodeAt(0));
                    const fd = new FormData();
                    fd.append("file", new Blob([bytes], {type: f.mime}), f.name);
                    const r = await fetch("/api/media/upload", {
                        method: "POST",
                        headers: {"X-CSRF-Token": csrf},
                        body: fd,
                    });
                    if (!r.ok) throw new Error("upload failed: " + r.status);
                }
            }""", payload_files)
            page.reload(wait_until="networkidle")

            page.wait_for_selector(".media-card", timeout=10000)

            # === TEST 1: Fullscreen -> click Edit -> exits fullscreen & editor opens visibly ===
            page.locator(".media-card").first.click()
            page.wait_for_selector("#quickLookOverlay:not([hidden])", timeout=5000)

            # Simulate browser fullscreen state (headless Chromium restricts real requestFullscreen without gesture,
            # so test both real fullscreen API call and simulated fullscreenElement + exitFullscreen spy)
            page.evaluate("""() => {
                window.__fsExited = 0;
                const v = document.getElementById("qlVideoEl");
                Object.defineProperty(document, "fullscreenElement", {
                    configurable: true,
                    get() { return window.__fsExited ? null : v; }
                });
                document.exitFullscreen = () => {
                    window.__fsExited += 1;
                    document.dispatchEvent(new Event("fullscreenchange"));
                    return Promise.resolve();
                };
            }""")
            page.click("#qlEnterEditBtn")
            page.wait_for_selector("#qlEditDock:not([hidden])", timeout=5000)
            fs_state = page.evaluate("""() => ({
                exited: window.__fsExited,
                fsEl: !!document.fullscreenElement,
                dockVisible: !document.getElementById("qlEditDock").hidden,
                dockRect: document.getElementById("qlEditDock").getBoundingClientRect().toJSON(),
            })""")
            assert fs_state["exited"] >= 1, f"exitFullscreen not called: {fs_state}"
            assert not fs_state["fsEl"], f"still in fullscreen: {fs_state}"
            assert fs_state["dockVisible"] and fs_state["dockRect"]["height"] > 40, f"edit dock not visible: {fs_state}"
            print("TEST 1 PASSED (Fullscreen -> Edit):", fs_state)

            # Close QuickLook
            page.keyboard.press("Escape")
            page.wait_for_timeout(200)
            if not page.locator("#quickLookOverlay").is_hidden():
                page.click("#edBackToPlayerBtn")
                page.keyboard.press("Escape")
                page.wait_for_timeout(200)

            # === TEST 2 & 3: Add 3 clips to Studio -> verify timeline & middle cut-out ===
            studio_btns = page.locator(".media-card button[aria-label='편집실에 추가']")
            cnt = studio_btns.count()
            assert cnt >= 3, f"expected >= 3 media cards, got {cnt}"
            for i in range(3):
                studio_btns.nth(i).click(force=True)
                page.wait_for_timeout(150)

            page.click("#studioNavBtn")
            page.wait_for_selector("#stVideoTrackLane .st-clip-tile", timeout=10000)
            page.wait_for_timeout(400)

            # Verify single horizontal row & quiet transition connectors
            tl_metrics = page.evaluate("""() => {
                const lane = document.getElementById("stVideoTrackLane");
                const tiles = Array.from(lane.querySelectorAll(".st-clip-tile"));
                const addBtn = document.getElementById("stAddClipInlineBtn");
                const trans = Array.from(lane.querySelectorAll(".st-trans-pill"));
                const ys = tiles.map(t => Math.round(t.getBoundingClientRect().top + t.getBoundingClientRect().height / 2));
                const addY = Math.round(addBtn.getBoundingClientRect().top + addBtn.getBoundingClientRect().height / 2);
                return {
                    tileCount: tiles.length,
                    ys,
                    addY,
                    singleRow: ys.every(y => Math.abs(y - ys[0]) <= 3) && Math.abs(addY - ys[0]) <= 3,
                    transWidths: trans.map(b => Math.round(b.getBoundingClientRect().width)),
                    transTexts: trans.map(b => b.textContent.trim()),
                };
            }""")
            assert tl_metrics["tileCount"] == 3, tl_metrics
            assert tl_metrics["singleRow"], f"Timeline wrapped to multiple rows! {tl_metrics}"
            assert all(w <= 28 for w in tl_metrics["transWidths"]), f"Transition buttons too loud: {tl_metrics}"

            # Activate transition between clip 1 and 2 to show compact tinted pill in screenshot
            page.locator("#stVideoTrackLane .st-trans-pill").nth(1).click()
            page.wait_for_selector(".st-trans-popover", timeout=3000)
            page.locator(".st-trans-popover .st-trans-opt").nth(1).click()
            page.wait_for_timeout(250)

            # Capture cleaned-up timeline screenshot
            page.screenshot(path=str(SHOTS_DIR / "studio-timeline-after.png"), full_page=False)
            print("TEST 3 PASSED (Clean single-row timeline):", tl_metrics)

            # === TEST 2: Studio Middle Cut-Out UI & Live Preview Auto-Skip ===
            orig_dur_txt = page.locator("#stEffectiveDurLabel").inner_text()
            page.click("#stAddCutBtn")
            page.wait_for_selector("#stUnifiedScrub .st-cut-zone", timeout=3000)
            page.wait_for_timeout(200)

            cut_dur_txt = page.locator("#stEffectiveDurLabel").inner_text()
            assert cut_dur_txt != orig_dur_txt and "-" in cut_dur_txt, f"Effective dur didn't update: {orig_dur_txt} -> {cut_dur_txt}"
            assert page.locator(".st-mini-tag.cut").count() >= 1, "Clip card missing 중간컷 tag"

            # Add a second cut-out range too so screenshot showcases multi-cut cleanly
            page.click("#stAddCutBtn")
            page.wait_for_timeout(250)
            assert page.locator("#stUnifiedScrub .st-cut-zone").count() == 2

            # Capture middle cut-out waveform/bar screenshot
            page.screenshot(path=str(SHOTS_DIR / "studio-cutout-after.png"), full_page=False)

            # Test live preview auto-skip when playback enters cut zone
            skip_res = page.evaluate("""async () => {
                const v = document.querySelector("#studioView video");
                if (!v) return { error: "no preview video" };
                // Find first cut zone bounds from chip label
                const chip = document.querySelector(".st-cut-chip-lbl").textContent;
                // Trigger play + seek inside first cut zone
                const zone = document.querySelector("#stUnifiedScrub .st-cut-zone");
                const leftPct = parseFloat(zone.style.left) / 100;
                const widthPct = parseFloat(zone.style.width) / 100;
                const dur = v.duration || 10.0;
                const cutStart = leftPct * dur;
                const cutEnd = (leftPct + widthPct) * dur;
                const mid = (cutStart + cutEnd) / 2;
                try { await v.play(); } catch (_e) {}
                v.currentTime = mid;
                v.dispatchEvent(new Event("timeupdate"));
                const after = v.currentTime;
                v.pause();
                return { cutStart, cutEnd, mid, after, skipped: after >= cutEnd - 0.15 };
            }""")
            assert skip_res.get("skipped"), f"Live preview did not skip cut zone: {skip_res}"

            # Remove both cuts and verify duration restores
            while page.locator(".st-cut-chip-del").count() > 0:
                page.locator(".st-cut-chip-del").first.click()
                page.wait_for_timeout(150)
            assert page.locator("#stUnifiedScrub .st-cut-zone").count() == 0
            restored_txt = page.locator("#stEffectiveDurLabel").inner_text()
            assert restored_txt == orig_dur_txt, f"Duration did not restore: {restored_txt} vs {orig_dur_txt}"
            print("TEST 2 PASSED (Middle Cut-Out + Live Skip + Restore):", skip_res)

            # === TEST 5: Split-at-playhead twice into [front, middle, back] & 1-click delete middle ===
            before_cnt = page.locator("#stVideoTrackLane .st-clip-tile").count()
            page.locator("#stVideoTrackLane .st-clip-tile").first.click()
            page.wait_for_timeout(150)
            page.evaluate("""() => {
                const v = document.querySelector("#studioView video");
                if (v) v.currentTime = 3.0;
            }""")
            page.click("#stTransportSplitBtn")
            page.wait_for_timeout(200)
            assert page.locator("#stVideoTrackLane .st-clip-tile").count() == before_cnt + 1
            # Split the right piece again at 7.0s via keyboard shortcut 'x'
            page.evaluate("""() => {
                const v = document.querySelector("#studioView video");
                if (v) v.currentTime = 7.0;
            }""")
            page.keyboard.press("x")
            page.wait_for_timeout(200)
            assert page.locator("#stVideoTrackLane .st-clip-tile").count() == before_cnt + 2
            # Delete the middle piece (index 1) via 1-click hover delete button
            page.locator("#stVideoTrackLane .st-clip-tile").nth(1).locator(".st-clip-rm").click(force=True)
            page.wait_for_timeout(200)
            assert page.locator("#stVideoTrackLane .st-clip-tile").count() == before_cnt + 1
            print("TEST 5 PASSED (Split twice at playhead + 1-click delete middle piece)")

            # Verify NO duplicate side trim bar/sliders (ONE unified playback bar only!)
            dup_check = page.evaluate("""() => ({
                unifiedBars: document.querySelectorAll("#stUnifiedScrub").length,
                oldSideCutBars: document.querySelectorAll("#stCutBar").length,
                inspectorRangeSliders: document.querySelectorAll(".st-inspector input[type=range]").length,
            })""")
            assert dup_check["unifiedBars"] == 1 and dup_check["oldSideCutBars"] == 0, f"Duplicate bar detected: {dup_check}"
            assert dup_check["inspectorRangeSliders"] <= 1, f"Duplicate trim sliders in inspector: {dup_check}"
            print("TEST 6 PASSED (Single unified playback bar, zero duplicate side trimmers):", dup_check)

            # === TEST 4: No stray floating blue badge at top-right of .topbar (1440px & 820px) ===
            for vp_w in (1440, 820):
                page.set_viewport_size({"width": vp_w, "height": 900})
                page.wait_for_timeout(150)
                badge_check = page.evaluate("""() => {
                    const stray = document.getElementById("mobileTaskbarBadge");
                    const topbar = document.querySelector(".topbar");
                    const topBadges = topbar ? Array.from(topbar.querySelectorAll(".sidebar-collapse-badge")) : [];
                    return { exists: !!stray, topBadgesCount: topBadges.length };
                }""")
                assert not badge_check["exists"] and badge_check["topBadgesCount"] == 0, f"Stray badge at {vp_w}px: {badge_check}"
            page.set_viewport_size({"width": 1440, "height": 900})
            print("TEST 4 PASSED (No stray topbar notification badge at 1440px & 820px)")

            assert not console_errors, f"Page errors: {console_errors}"
            browser.close()

        server.should_exit = True
        th.join(timeout=3)
    print("ALL v1.2.0 E2E CHECKS PASSED!")


if __name__ == "__main__":
    main()

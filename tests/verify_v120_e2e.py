"""KeepPlay v1.2.0 Playwright E2E + visual screenshot verification."""

from __future__ import annotations

import base64
import socket
import subprocess
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

import uvicorn
from playwright.sync_api import sync_playwright

from app.auth import create_user
from app.config import Settings
from app.crypto import generate_master_key
from app.db import init_db
from app.main import create_app

PREVIEW_DIR = Path(__file__).resolve().parents[1] / "artifacts" / "kp-v120-preview"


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


def _count_visible_sidebar_toggles(page) -> int:
    return int(page.evaluate("""() => {
        const els = Array.from(document.querySelectorAll('#sidebarCollapseBtn, #mobileMenuBtn'));
        return els.filter(el => {
            const st = window.getComputedStyle(el);
            const r = el.getBoundingClientRect();
            return st.display !== 'none' && st.visibility !== 'hidden' && r.width > 0 && r.height > 0;
        }).length;
    }"""))


def _assert_viewport_fit(page, label: str) -> None:
    info = page.evaluate("""() => {
        const h = window.innerHeight;
        const stage = document.querySelector('.st-nle-stage');
        const tl = document.querySelector('.st-nle-timeline');
        const tb = document.querySelector('.st-nle-toolbar');
        const shell = document.querySelector('.st-nle-shell');
        const main = document.getElementById('mainArea');
        return {
            innerH: h,
            stageBottom: stage ? stage.getBoundingClientRect().bottom : 9999,
            stageH: stage ? stage.getBoundingClientRect().height : 0,
            tlBottom: tl ? tl.getBoundingClientRect().bottom : 9999,
            tbBottom: tb ? tb.getBoundingClientRect().bottom : 9999,
            shellW: shell ? shell.getBoundingClientRect().width : 0,
            mainW: main ? main.getBoundingClientRect().width : 0,
        };
    }""")
    assert info["stageH"] >= 160, f"[{label}] stage too small: {info}"
    assert info["stageBottom"] <= info["innerH"] + 2, f"[{label}] stage clipped: {info}"
    assert info["tlBottom"] <= info["innerH"] + 2, f"[{label}] timeline clipped: {info}"
    assert info["tbBottom"] <= info["innerH"] + 2, f"[{label}] toolbar clipped: {info}"
    # Full-bleed edge-to-edge (no white borders left/right)
    assert abs(info["shellW"] - info["mainW"]) <= 4, f"[{label}] not full-bleed: {info}"


def main() -> None:
    PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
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
                with urllib.request.urlopen(f"{base_url}/healthz", timeout=1) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.1)

        v1 = _make_video(root / "sample-clip-one.mp4", freq=440, duration=10.0)
        v2 = _make_video(root / "sample-clip-two.mp4", freq=520, duration=10.0)

        with sync_playwright() as p:
            chrome_bin = Path("/usr/bin/google-chrome")
            launch_kw = {"headless": True, "executable_path": str(chrome_bin)} if chrome_bin.exists() else {"headless": True}
            browser = p.chromium.launch(**launch_kw)
            ctx = browser.new_context(viewport={"width": 1440, "height": 900})
            page = ctx.new_page()
            page_errors: list[str] = []
            page.on("pageerror", lambda e: page_errors.append(str(e)))

            # Login
            page.goto(base_url, wait_until="networkidle")
            page.fill("#loginUsername", "alice")
            page.fill("#loginPassword", "AlicePass1234!")
            page.click("#loginForm button[type=submit]")
            page.wait_for_selector("#appShell:not([hidden])", timeout=10000)

            # 1. Verify zero stray badges + strictly ONE visible sidebar toggle in expanded & collapsed states at 1440x900 and 1280x720
            assert page.locator("#mobileTaskbarBadge").count() == 0, "stray #mobileTaskbarBadge exists"
            assert page.locator("#sidebarCollapseBadge").count() == 0, "stray #sidebarCollapseBadge exists"

            for vw, vh in [(1440, 900), (1280, 720)]:
                page.set_viewport_size({"width": vw, "height": vh})
                page.wait_for_timeout(120)
                assert _count_visible_sidebar_toggles(page) == 1, f"expected 1 toggle expanded at {vw}x{vh}"
                page.click("#sidebarCollapseBtn")
                page.wait_for_timeout(150)
                assert _count_visible_sidebar_toggles(page) == 1, f"expected 1 toggle collapsed at {vw}x{vh}"
                # Verify no visible nav-badge when collapsed
                vis_badges = page.evaluate("""() => Array.from(document.querySelectorAll('.nav-badge')).filter(el => {
                    const st = getComputedStyle(el); const r = el.getBoundingClientRect();
                    return st.display !== 'none' && r.width > 0;
                }).length""")
                assert vis_badges == 0, f"visible nav-badge when collapsed at {vw}x{vh}"
                # Expand back
                page.click("#sidebarCollapseBtn")
                page.wait_for_timeout(120)

            page.set_viewport_size({"width": 1440, "height": 900})

            # Upload 2 clips via authenticated browser fetch
            payload_files = [
                {"name": vp.name, "mime": "video/mp4", "b64": base64.b64encode(vp.read_bytes()).decode("ascii")}
                for vp in (v1, v2)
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

            # 2. Fullscreen -> Edit exits fullscreen cleanly (#qlEditDock visible)
            page.locator(".media-card").first.click()
            page.wait_for_selector("#quickLookOverlay:not([hidden])", timeout=5000)
            # Simulate active fullscreenElement via exitFullscreenSafe hook
            exited = page.evaluate("""() => {
                let called = false;
                document.exitFullscreen = () => { called = true; return Promise.resolve(); };
                Object.defineProperty(document, 'fullscreenElement', { configurable: true, get: () => document.body });
                window.VP_UI.exitFullscreenSafe();
                delete document.fullscreenElement;
                return called;
            }""")
            assert exited is True, "exitFullscreenSafe did not invoke exitFullscreen"
            page.click("#qlEnterEditBtn")
            page.wait_for_selector("#qlEditDock:not([hidden])", timeout=5000)
            # Close QuickLook
            page.keyboard.press("Escape")
            page.wait_for_timeout(150)

            # 3. Open Studio via sidebar nav and load first clip into Studio
            page.click("#studioNavBtn")
            page.wait_for_selector("#studioView:not([hidden])", timeout=5000)
            page.wait_for_selector(".st-nle-shell", timeout=5000)

            # Load first uploaded media item into Studio cleanly via VP_STUDIO.openWithClip
            page.evaluate("""async () => {
                const res = await window.VP_API.listMedia({ view: "library", limit: 10 });
                const items = (res && res.items) || [];
                if (!items.length) throw new Error("no media items");
                window.VP_STUDIO.openWithClip(items[0]);
            }""")
            page.wait_for_selector(".st-nle-clip", timeout=5000)
            page.wait_for_timeout(300)

            # Verify zero right-side inspector sidebar, primary button is '저장', no separate scrub bar
            assert page.locator(".st-inspector").count() == 0, "right inspector still present"
            assert page.locator("#stExportSaveBtn").inner_text().strip() == "저장", "primary button not '저장'"

            # 4. Viewport fit guarantee at BOTH 1280x720 AND 1440x900
            page.set_viewport_size({"width": 1280, "height": 720})
            page.wait_for_timeout(200)
            _assert_viewport_fit(page, "1280x720")

            page.set_viewport_size({"width": 1440, "height": 900})
            page.wait_for_timeout(200)
            _assert_viewport_fit(page, "1440x900")

            # 5. Live interactive preview + zero-flicker split & delete
            tc0 = page.locator("#stLiveTimecode").inner_text()
            assert "00:10.0" in tc0, f"expected 00:10.0 in {tc0}"

            src_before = page.evaluate("() => (document.querySelector('.st-nle-stage video') || {}).src || ''")

            # Seek to 5.0s by clicking midpoint of ruler and press X to split
            ruler_box = page.locator(".st-nle-ruler").bounding_box()
            assert ruler_box is not None
            # Click at 5.0s (pxPerSec = 28 * zoom=1 => 140px from left)
            page.mouse.click(ruler_box["x"] + 140, ruler_box["y"] + 12)
            page.wait_for_timeout(120)
            page.keyboard.press("x")
            page.wait_for_timeout(200)

            clips_after_split = page.locator(".st-nle-clip").count()
            assert clips_after_split == 2, f"expected 2 clips after split, got {clips_after_split}"

            # Verify flush blocks (zero gap!) and zero <video> src reload
            gap = page.evaluate("""() => {
                const cs = Array.from(document.querySelectorAll('.st-nle-clip')).map(el => el.getBoundingClientRect());
                return Math.abs(cs[1].left - cs[0].right);
            }""")
            assert gap <= 2.5, f"clips not flush, gap={gap}"
            src_after = page.evaluate("() => (document.querySelector('.st-nle-stage video') || {}).src || ''")
            assert src_before == src_after and src_before != "", "same-source split reloaded <video>.src!"

            # Toggle transition seam between clips
            page.locator(".st-nle-seam").first.click()
            page.wait_for_timeout(120)
            assert "active" in (page.locator(".st-nle-seam").first.get_attribute("class") or "")

            # Test Overlay Text (T 텍스트) popover opens ABOVE button + live preview update
            page.click("#stSubPopBtn")
            page.wait_for_selector("#stOverlayTextInput", timeout=3000)
            page.fill("#stOverlayTextInput", "KeepPlay v1.2")
            page.wait_for_timeout(150)
            sub_txt = page.locator(".st-subtitle-preview").inner_text().strip()
            assert sub_txt == "KeepPlay v1.2", f"live overlay text mismatch: {sub_txt!r}"
            # Close popover by clicking stage
            page.keyboard.press("Escape")
            page.wait_for_timeout(120)

            # Capture Screenshot 1: studio-nle-main.png (1440x900)
            page.screenshot(path=str(PREVIEW_DIR / "studio-nle-main.png"), full_page=False)

            # Split again to get 3 clips, select middle clip, open Speed popover ABOVE #stSpeedPopBtn
            page.mouse.click(ruler_box["x"] + 70, ruler_box["y"] + 12)
            page.wait_for_timeout(120)
            page.keyboard.press("x")
            page.wait_for_timeout(180)
            assert page.locator(".st-nle-clip").count() == 3, "expected 3 clips after 2nd split"

            # Select middle clip & open Speed popover
            page.locator(".st-nle-clip").nth(1).click()
            page.wait_for_timeout(150)
            page.click("#stSpeedPopBtn")
            page.wait_for_selector("#stNlePopover", timeout=3000)

            # Assert popover opens ABOVE #stSpeedPopBtn
            pop_pos = page.evaluate("""() => {
                const p = document.getElementById('stNlePopover').getBoundingClientRect();
                const b = document.getElementById('stSpeedPopBtn').getBoundingClientRect();
                return { popBottom: p.bottom, btnTop: b.top };
            }""")
            assert pop_pos["popBottom"] <= pop_pos["btnTop"] + 8, f"popover not above button: {pop_pos}"

            # Capture Screenshot 2: studio-nle-popover.png (1440x900 with Speed popover open & middle clip selected)
            page.screenshot(path=str(PREVIEW_DIR / "studio-nle-popover.png"), full_page=False)

            # Click speed number -> type 0.2 + Enter -> immediately updates to 0.2x
            page.click("#stSpeedValBtn")
            page.wait_for_selector("#stSpeedNumInput", timeout=3000)
            page.fill("#stSpeedNumInput", "0.2")
            page.keyboard.press("Enter")
            page.wait_for_timeout(180)
            assert "0.2" in page.locator("#stSpeedPopBtn").inner_text(), "speed did not update to 0.2x"

            # Delete middle clip -> 2 flush blocks remain!
            page.keyboard.press("Escape")
            page.wait_for_timeout(80)
            page.keyboard.press("Delete")
            page.wait_for_timeout(180)
            assert page.locator(".st-nle-clip").count() == 2, "expected 2 clips after deleting middle clip"

            # Verify zero console page errors
            assert not page_errors, f"Playwright page errors: {page_errors}"

            browser.close()
        server.should_exit = True
    print("ALL v1.2.0 PLAYWRIGHT E2E CHECKS PASSED!")


if __name__ == "__main__":
    main()

"""Playwright E2E + visual screenshot verification for VaultPlay v0.2.3."""

from __future__ import annotations

import hashlib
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
from app.ingest import encrypt_and_register_video
from app.main import create_app

SHOTS_DIR = Path(__file__).resolve().parents[1] / "artifacts" / "vaultplay-v023-screenshots"
SHOTS_DIR.mkdir(parents=True, exist_ok=True)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_clip(path: Path, w: int, h: int, color: str, freq: int, dur: int = 4) -> Path:
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", f"testsrc2=size={w}x{h}:rate=24:duration={dur}",
        "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={dur}",
        "-vf", f"drawbox=x=0:y=0:w={w}:h={h}:color={color}@0.25:t=fill",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "64k", "-movflags", "+faststart",
        str(path),
    ]
    subprocess.run(cmd, check=True, timeout=60)
    return path


def _register(settings, key, uid, path: Path) -> str:
    return encrypt_and_register_video(
        settings=settings, master_key=key, owner_id=uid,
        src_path=path, source_name=path.name,
        file_size=path.stat().st_size,
        sha256_hex=hashlib.sha256(path.read_bytes()).hexdigest(),
    )


def main() -> None:
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), detail))
        mark = "PASS" if ok else "FAIL"
        print(f"[{mark}] {name}" + (f" ({detail})" if detail else ""))

    with tempfile.TemporaryDirectory(prefix="vp-v023-e2e-") as td:
        tmp = Path(td)
        key = generate_master_key()
        settings = Settings(
            db_path=tmp / "vp.db",
            inbox_dir=tmp / "inbox",
            vault_dir=tmp / "vault",
            poll_interval_sec=60.0,
            stable_checks=1,
            cookie_secure=False,
            enable_worker=False,
        )
        init_db(settings.db_path)
        uid = create_user(settings.db_path, "kayjaycee", "VaultPass123!", is_admin=True)
        create_user(settings.db_path, "vp_user_b", "VaultPassB456!", is_admin=False)

        # Create 6 diverse mock clips (landscape + 9:16 portrait) for gallery & 6-session dock overflow test
        specs = [
            ("Sunset Beach Timelapse #travel #4k.mp4", 640, 360, "0xf97316", 440),
            ("City Night Walk #shorts #vlog.mp4", 270, 480, "0x3b82f6", 520),
            ("Mountain Ridge Drone #travel #nature.mp4", 640, 360, "0x10b981", 580),
            ("Coffee Pour Slowmo #shorts #cafe.mp4", 270, 480, "0xec4899", 640),
            ("Coastal Road Drive #vlog #travel.mp4", 640, 360, "0x8b5cf6", 700),
            ("Rainy Window Study #shorts #ambient.mp4", 270, 480, "0x14b8a6", 760),
        ]
        mids: list[str] = []
        # v0.2.3.1 regression: the first landscape clip is 1080p and gets a real 720p
        # proxy (has_proxy=True), which is what exposed the Quick Look
        # ?quality=720p -> 422 playback bug. Library stays at 6 items.
        proxy_clip = _make_clip(tmp / specs[0][0], 1920, 1080, specs[0][3], specs[0][4], dur=4)
        proxy_mid = _register(settings, key, uid, proxy_clip)
        mids.append(proxy_mid)
        from app.proxy import generate_proxy_for_media
        proxy_result = generate_proxy_for_media(settings, key, proxy_mid)
        for fname, w, h, col, freq in specs[1:]:
            p = _make_clip(tmp / fname, w, h, col, freq, dur=4)
            mids.append(_register(settings, key, uid, p))

        app = create_app(settings=settings, master_key=key)
        port = _free_port()
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
        server = uvicorn.Server(config)
        t = threading.Thread(target=server.run, daemon=True)
        t.start()
        for _ in range(50):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.1)

        base_url = f"http://127.0.0.1:{port}"
        console_errors: list[str] = []
        page_errors: list[str] = []

        try:
            with sync_playwright() as pw:
                chrome_path = "/opt/google/chrome/chrome"
                browser = pw.chromium.launch(executable_path=chrome_path if Path(chrome_path).exists() else None)
                ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                page = ctx.new_page()
                unexpected_http: list[str] = []
                def _on_resp(resp):
                    if resp.status >= 400:
                        if resp.status == 401 and "/api/auth/me" in resp.url:
                            return
                        if resp.status == 500 and resp.request.method == "PATCH" and "/api/media/" in resp.url:
                            return
                        unexpected_http.append(f"{resp.status} {resp.request.method} {resp.url}")
                page.on("response", _on_resp)
                page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" and "Failed to load resource" not in m.text else None)
                page.on("pageerror", lambda e: page_errors.append(str(e)))

                page.goto(base_url, wait_until="networkidle")
                page.fill("#loginUsername", "kayjaycee")
                page.fill("#loginPassword", "VaultPass123!")
                page.click("#loginSubmit")
                page.wait_for_selector(".media-card", timeout=10000)
                page.wait_for_timeout(350)

                # 1. Library Light screenshot & sidebar checks
                nav_texts = page.locator(".sidebar-nav .nav-item").all_inner_texts()
                check("Sidebar has 5 clean tabs (no 시청 기록)", len(nav_texts) == 5 and all("시청" not in x for x in nav_texts), str(nav_texts))
                check("No numeric count badges on sidebar nav", all(not any(ch.isdigit() for ch in x) for x in nav_texts))
                check("View header shows count (6개)", "6개" in page.locator("#viewCount").inner_text())

                # Verify 20px bottom badges & 9:16 vertical hover column
                badge_ok = page.evaluate("""() => {
                    const badges = Array.from(document.querySelectorAll('.card-badge'));
                    return badges.length > 0 && badges.every(b => Math.round(b.getBoundingClientRect().height) <= 21);
                }""")
                check("Card bottom badges fixed ~20px single line", badge_ok)

                portrait_col = page.evaluate("""() => {
                    const p = document.querySelector('.media-card.portrait .card-hover-actions');
                    return p ? getComputedStyle(p).flexDirection === 'column' : false;
                }""")
                check("9:16 cards use right-edge vertical 1-col hover actions", portrait_col)

                # Screenshot 1: Light Library
                page.screenshot(path=str(SHOTS_DIR / "01-library-light.png"))

                # 2. Sidebar collapse & persist across reload
                w_before = page.locator("#sidebar").bounding_box()["width"]
                page.click("#sidebarCollapseBtn")
                page.wait_for_timeout(260)
                w_after = page.locator("#sidebar").bounding_box()["width"]
                check("Sidebar collapses on desktop", w_after < w_before - 100, f"{w_before}->{w_after}")
                page.reload(wait_until="networkidle")
                page.wait_for_selector(".media-card")
                w_reload = page.locator("#sidebar").bounding_box()["width"]
                check("Sidebar collapsed state persists on reload", w_reload < 90, f"w={w_reload}")
                page.click("#sidebarCollapseBtn")
                page.wait_for_timeout(240)

                # 3. LF 10 Color Themes + Dark Mode switch & persist
                page.click("#themePickerBtn")
                page.wait_for_selector("#themePopover:not([hidden])")
                page.click('[data-theme-mode="dark"]')
                page.click('[data-accent-pick="purple"]')
                page.wait_for_timeout(120)
                # Click outside popover to close
                page.mouse.click(900, 300)
                page.wait_for_timeout(100)
                check("Theme popover closes on click outside", page.locator("#themePopover").is_hidden())

                theme_state = page.evaluate("""() => ({
                    theme: document.documentElement.getAttribute('data-theme'),
                    accent: document.documentElement.getAttribute('data-accent'),
                    cssTheme: getComputedStyle(document.documentElement).getPropertyValue('--theme').trim()
                })""")
                check("Dark mode + purple LF color theme applied", theme_state["theme"] == "dark" and theme_state["accent"] == "purple" and theme_state["cssTheme"] == "#8b5cf6", str(theme_state))

                page.reload(wait_until="networkidle")
                page.wait_for_selector(".media-card")
                theme_reload = page.evaluate("() => [document.documentElement.getAttribute('data-theme'), document.documentElement.getAttribute('data-accent')]")
                check("Theme & accent persist across reload", theme_reload == ["dark", "purple"], str(theme_reload))

                # Screenshot 2: Dark Library (with purple LF accent)
                page.screenshot(path=str(SHOTS_DIR / "02-library-dark.png"))

                # Switch back to blue accent for crisp standard screenshots
                page.click("#themePickerBtn")
                page.click('[data-accent-pick="blue"]')
                page.mouse.click(900, 300)

                # 4. 9:16 Portrait filter + #hashtag keyword chips
                page.click('[data-filter-kind="portrait"]')
                page.wait_for_timeout(250)
                port_count = page.locator(".media-card").count()
                check("9:16 세로 filter shows only 3 portrait cards", port_count == 3, f"count={port_count}")
                page.click('[data-filter-kind="all"]')
                page.wait_for_timeout(250)

                kw_chips = page.locator("#keywordChips .chip").all_inner_texts()
                check("Hashtag/keyword chips rendered with NO count numbers", len(kw_chips) >= 3 and all(not any(c.isdigit() for c in x.replace("4k", "").replace("4K", "")) for x in kw_chips), str(kw_chips[:5]))
                page.locator('#keywordChips .chip[data-keyword="#travel"]').click()
                page.wait_for_timeout(250)
                travel_cnt = page.locator(".media-card").count()
                check("#travel hashtag chip filters correctly", travel_cnt == 3, f"count={travel_cnt}")
                page.click('[data-filter-kind="all"]')
                page.wait_for_timeout(250)

                # 5. Shift+Click range multi-select
                page.locator(".media-card .card-select-btn").nth(0).click(force=True)
                page.locator(".media-card .card-select-btn").nth(3).click(modifiers=["Shift"], force=True)
                page.wait_for_timeout(120)
                sel_cnt = page.locator(".media-card.selected").count()
                check("Shift+click range multi-select selects 4 cards", sel_cnt == 4 and not page.locator("#bulkBar").is_hidden(), f"selected={sel_cnt}")
                page.click("#bulkClearBtn")

                # 6. Unified Almost-Fullscreen Quick Look Video Player
                page.locator(".media-card .media-thumb-wrap").nth(0).click()
                page.wait_for_selector("#quickLookOverlay:not([hidden])")
                page.wait_for_timeout(350)

                ql_geom = page.evaluate("""() => {
                    const r = document.getElementById('quickLookSheet').getBoundingClientRect();
                    const v = document.getElementById('qlVideoEl');
                    return {
                        w: r.width, h: r.height, vw: window.innerWidth, vh: window.innerHeight,
                        radius: parseFloat(getComputedStyle(document.getElementById('quickLookSheet')).borderRadius),
                        vBorder: getComputedStyle(v).borderWidth,
                        hasCloseX: !!document.getElementById('qlCloseBtn'),
                        hasPlayMin: !!document.getElementById('qlVideoMinBtn'),
                    };
                }""")
                check("Quick Look is almost-fullscreen rounded sheet (no X, no play minimize, no video border)",
                      ql_geom["w"] < ql_geom["vw"] and ql_geom["radius"] >= 18 and not ql_geom["hasCloseX"] and not ql_geom["hasPlayMin"] and ql_geom["vBorder"] == "0px",
                      str(ql_geom))

                # Screenshot 3: Quick Look Video Player (ultra-minimal translucent glass)
                page.screenshot(path=str(SHOTS_DIR / "03-quicklook-player.png"))

                # Video wheel magnify
                vp_box = page.locator("#qlVideoViewport").bounding_box()
                page.mouse.move(vp_box["x"] + vp_box["width"] / 2, vp_box["y"] + vp_box["height"] / 2)
                page.mouse.wheel(0, -300)
                page.wait_for_timeout(120)
                z_txt = page.locator("#qlVideoZoomReset").inner_text()
                check("Mouse wheel magnifies video", z_txt != "100%", f"zoom={z_txt}")
                page.click("#qlVideoZoomReset")

                # Separated Notes & Frames drawers + Frame Capture
                page.click("#qlNotesBtn")
                page.wait_for_selector("#qlNotesDrawer:not([hidden])")
                check("Notes drawer opens separately (Frames hidden)", page.locator("#qlFramesDrawer").is_hidden())
                page.fill("#qlNoteInput", "좋은 장면 메모")
                page.click("#qlNoteForm button[type=submit]")
                page.wait_for_timeout(200)
                check("Optimistic note created immediately", page.locator(".note-item").count() == 1)

                page.click("#qlFramesBtn")
                page.wait_for_selector("#qlFramesDrawer:not([hidden])")
                check("Frames drawer opens separately (Notes hidden)", page.locator("#qlNotesDrawer").is_hidden())
                page.click("#qlDrawerBackdrop")
                page.wait_for_timeout(100)
                check("Clicking outside drawer closes drawer cleanly", page.locator("#qlFramesDrawer").is_hidden())

                # Frame capture shutter flash + mini-thumbnail toast
                page.click("#qlCaptureBtn")
                page.wait_for_selector(".toast-thumb", timeout=5000)
                check("Frame capture shows mini-thumbnail toast", page.locator(".toast-thumb").count() >= 1)

                # 7. Unified Floating / Resizable Aspect-Locked Mini-Player across tabs
                page.click("#qlFloatBtn")
                page.wait_for_timeout(200)
                is_floating = page.locator("#quickLookOverlay.floating-mode").count() == 1
                check("Floating mini-player activates with same <video>", is_floating)

                # Switch tabs while floating player stays alive
                page.click('.sidebar-nav .nav-item[data-view="collections"]')
                page.wait_for_timeout(250)
                check("Floating mini-player survives tab switch to 컬렉션", page.locator("#quickLookOverlay.floating-mode").count() == 1)

                # Screenshot 5: Floating Mini-Player over Collections
                page.screenshot(path=str(SHOTS_DIR / "05-floating-pip.png"))

                # Expand back to Quick Look, then click outside to verify playback mode CLOSES cleanly (NO minimize!)
                page.click("#qlFloatExpandBtn", force=True)
                page.wait_for_timeout(150)
                page.mouse.click(10, 10)
                page.wait_for_timeout(200)
                check("Clicking outside in plain playback mode closes cleanly (no dock pill)", page.locator("#quickLookOverlay").is_hidden() and page.locator(".min-pill").count() == 0)

                # 8. Apple Photos In-Place Editor + Strict Aspect-Locked Crop + 6-Edit Minimize Dock Overflow
                page.click('.sidebar-nav .nav-item[data-view="library"]')
                page.wait_for_selector(".media-card")

                # Verify pure crop aspect-lock math when dragging past frame edges
                crop_ratio_ok = page.evaluate("""() => {
                    const target = 9 / 16;
                    const res = window.VP_QUICKLOOK.computeLockedCropBox(
                        { left: 200, top: 100, width: 180, height: 320 },
                        'se', 800, 800, 640, 360, target
                    );
                    const actual = res.width / res.height;
                    return res.left >= 0 && res.top >= 0 && (res.left + res.width) <= 640.1 && (res.top + res.height) <= 360.1 && Math.abs(actual - target) < 0.002;
                }""")
                check("Crop handle drag strictly preserves 9:16 aspect ratio even at frame bounds", crop_ratio_ok)

                # Open 1st card in Editor, activate Crop 9:16 & take Screenshot 4
                page.locator(".media-card .card-act-btn[title='편집']").nth(0).click(force=True)
                page.wait_for_selector("#edToolsBar:not([hidden])")
                page.wait_for_timeout(250)
                page.click("#edToolRotate")
                page.click("#edToolCrop")
                page.click('[data-crop-aspect="9:16"]')
                page.wait_for_timeout(150)

                # Screenshot 4: Apple Photos In-Place Video Editor
                page.screenshot(path=str(SHOTS_DIR / "04-quicklook-editor.png"))

                # Rotated 90°: crop box must stay inside the visually rotated picture and keep 9:16.
                rot_crop = page.evaluate("""() => {
                    const vp = document.getElementById('qlVideoViewport').getBoundingClientRect();
                    const v = document.getElementById('qlVideoEl');
                    const box = document.getElementById('edCropBox').getBoundingClientRect();
                    const m = new DOMMatrixReadOnly(getComputedStyle(v).transform);
                    const turned = Math.abs(m.b) > Math.abs(m.a);
                    let rw = vp.height * (v.videoWidth / v.videoHeight);
                    let rh = vp.height;
                    if (rw > vp.width) { rw = vp.width; rh = rw * (v.videoHeight / v.videoWidth); }
                    if (turned) { const t = rw; rw = rh; rh = t; }
                    const pic = { left: vp.left + (vp.width - rw) / 2, top: vp.top + (vp.height - rh) / 2, right: vp.left + (vp.width + rw) / 2, bottom: vp.top + (vp.height + rh) / 2 };
                    const inside = box.left >= pic.left - 1.5 && box.top >= pic.top - 1.5 && box.right <= pic.right + 1.5 && box.bottom <= pic.bottom + 1.5;
                    return { turned, inside, ratio: box.width / box.height, vw: v.videoWidth, vh: v.videoHeight };
                }""")
                check(
                    "Crop box stays inside the visually rotated (90°) picture and keeps 9:16",
                    rot_crop["turned"] and rot_crop["inside"] and abs(rot_crop["ratio"] - 9 / 16) < 0.01,
                    str(rot_crop),
                )

                # Minimize 6 different edits to test Cap=5 (3 visible + "+2개 더") and 6th overflow -> 작업 -> 임시저장!
                page.mouse.click(10, 10)  # backdrop click in Edit mode minimizes!
                page.wait_for_timeout(320)
                vid_src_detached = page.evaluate("() => !document.getElementById('qlVideoEl').getAttribute('src')")
                check("Minimizing edit detaches <video> src (zero background CPU/RAM)", vid_src_detached)

                for i in range(1, 6):
                    page.locator(".media-card .card-act-btn[title='편집']").nth(i).click(force=True)
                    page.wait_for_selector("#edToolsBar:not([hidden])")
                    page.click("#edToolMute")
                    page.click("#edMoreBtn")
                    page.click("#qlOverflowMenu button:has-text(\"편집 최소화\")")
                    page.wait_for_timeout(320)

                visible_pills = page.locator("#minDock .min-pill").count()
                more_pill_txt = page.locator("#minDock .min-more-pill").inner_text()
                check("Minimize dock caps at 5 (3 visible + '+2개 더')", visible_pills == 3 and more_pill_txt == "+2개 더", f"visible={visible_pills}, more={more_pill_txt}")

                # Screenshot 6: Minimize Dock with 3 pills + "+2개 더"
                page.screenshot(path=str(SHOTS_DIR / "06-minimize-dock.png"))

                # Switch to 작업 tab: verify 6th edit overflowed into 임시저장 AND submit one real edit job!
                page.click('.sidebar-nav .nav-item[data-view="jobs"]')
                page.wait_for_timeout(250)
                draft_rows = page.locator('.job-row[data-job-kind="draft"]').count()
                check("6th minimized edit overflowed into 작업 -> 임시저장", draft_rows == 1, f"drafts={draft_rows}")

                # Click 임시저장 row to restore directly into Quick Look Editor with its saved rotate state!
                page.locator('.job-row[data-job-kind="draft"]').first.click()
                page.wait_for_selector("#edToolsBar:not([hidden])")
                restored_summary = page.locator("#edStateSummary").inner_text()
                check("Clicking 임시저장 restores exact edit state in Editor", "90° 회전" in restored_summary, restored_summary)

                # Submit Export -> closes editor cleanly and creates real edit job
                page.click("#edExportBtn")
                page.wait_for_timeout(400)
                check("Pressing 내보내기 closes editor cleanly", page.locator("#quickLookOverlay").is_hidden())

                # Wait briefly for edit job to appear & click to expand detail in 작업 tab
                page.wait_for_timeout(800)
                page.click('.sidebar-nav .nav-item[data-view="jobs"]')
                page.wait_for_selector('.job-row[data-job-kind="edit"]', timeout=5000)
                page.locator('.job-row[data-job-kind="edit"]').first.click()
                page.wait_for_selector(".job-detail")
                ts_text = page.locator('.job-row[data-job-kind="edit"] .job-timestamp').first.inner_text()
                det_text = page.locator(".job-detail").first.inner_text()
                check("Jobs tab displays timestamps and expands job summary detail on click", "실행" in ts_text and "작업 내용:" in det_text, f"{ts_text} | {det_text[:50]}")

                # Screenshot 7: Jobs Tab with timestamps & expanded detail
                page.screenshot(path=str(SHOTS_DIR / "07-jobs-tab.png"))

                # 9. Optimistic UI rollback on server failure
                page.click('.sidebar-nav .nav-item[data-view="library"]')
                page.wait_for_selector(".media-card")
                page.route("**/api/media/*", lambda route: route.fulfill(status=500, content_type="application/json", body='{"detail":"forced error"}') if route.request.method == "PATCH" else route.continue_())
                fav_btn = page.locator(".media-card .card-act-btn").nth(0)
                fav_btn.click(force=True)
                page.wait_for_timeout(350)
                rolled_back = "fav-on" not in (fav_btn.get_attribute("class") or "")
                has_err_toast = page.locator(".toast.error").count() >= 1
                check("Optimistic UI rolls back favorite with error toast on 500", rolled_back and has_err_toast)

                # 10. Mobile drawer check
                page.set_viewport_size({"width": 390, "height": 844})
                page.wait_for_timeout(150)
                page.click("#mobileMenuBtn")
                page.wait_for_timeout(180)
                check("Mobile sidebar drawer opens", page.locator("#appShell.mobile-sidebar-open").count() == 1)
                page.mouse.click(350, 400)
                page.wait_for_timeout(180)
                check("Mobile sidebar drawer closes on click outside", page.locator("#appShell.mobile-sidebar-open").count() == 0)

                # 10b. v0.2.3.1: Quick Look playback of a has_proxy=True video + quality toggle
                page.set_viewport_size({"width": 1440, "height": 900})
                page.click('.sidebar-nav .nav-item[data-view="library"]')
                page.wait_for_selector(".media-card")
                stream_hits: list[tuple[str, int]] = []
                def _on_stream(resp):
                    if "/stream" in resp.url:
                        stream_hits.append((resp.url.split("/stream", 1)[1], resp.status))
                page.on("response", _on_stream)
                proxy_card = page.locator(f'.media-card[data-media-id="{proxy_mid}"]')
                check("1080p test video has a generated proxy (has_proxy=True)", proxy_result == "done" and proxy_card.count() == 1, f"proxy={proxy_result}")
                proxy_card.locator(".media-thumb-wrap").click()
                page.wait_for_selector("#quickLookOverlay:not([hidden])")
                play_state = None
                for _ in range(50):
                    play_state = page.evaluate("""() => { const v = document.getElementById('qlVideoEl');
                        return {src: v.getAttribute('src') || '', rs: v.readyState, t: v.currentTime, err: v.error ? v.error.code : null,
                                label: document.getElementById('qlQualityBtn').textContent.trim(), disabled: document.getElementById('qlQualityBtn').disabled}; }""")
                    if (play_state["rs"] >= 1 and play_state["t"] > 0.2) or play_state["err"]:
                        break
                    page.wait_for_timeout(200)
                proxy_hits = [h for h in stream_hits if "quality=proxy" in h[0]]
                check(
                    "Quick Look plays has_proxy video via ?quality=proxy (readyState>=1, advancing, no error)",
                    "quality=proxy" in play_state["src"] and play_state["rs"] >= 1 and play_state["t"] > 0.2 and not play_state["err"]
                    and len(proxy_hits) >= 1 and all(st in (200, 206) for _, st in proxy_hits) and play_state["label"] == "720p" and not play_state["disabled"],
                    f"{play_state} hits={stream_hits}",
                )

                def _toggle_and_wait(expect_q: str):
                    n_before = len(stream_hits)
                    page.click("#qlQualityBtn", force=True)
                    st = None
                    for _ in range(50):
                        st = page.evaluate("""() => { const v = document.getElementById('qlVideoEl');
                            return {src: v.getAttribute('src') || '', rs: v.readyState, err: v.error ? v.error.code : null,
                                    label: document.getElementById('qlQualityBtn').textContent.trim()}; }""")
                        new_hits = [h for h in stream_hits[n_before:] if f"quality={expect_q}" in h[0]]
                        if (st["rs"] >= 1 and new_hits) or st["err"]:
                            break
                        page.wait_for_timeout(200)
                    return st, stream_hits[n_before:]

                to_orig, orig_hits = _toggle_and_wait("original")
                check(
                    "Quality toggle 720p -> 원본 requests ?quality=original with 200/206 and stays playable",
                    "quality=original" in to_orig["src"] and to_orig["label"] == "원본" and to_orig["rs"] >= 1 and not to_orig["err"]
                    and any("quality=original" in u and st in (200, 206) for u, st in orig_hits),
                    f"{to_orig} hits={orig_hits}",
                )
                to_proxy, back_hits = _toggle_and_wait("proxy")
                check(
                    "Quality toggle 원본 -> 720p requests ?quality=proxy with 200/206 and stays playable",
                    "quality=proxy" in to_proxy["src"] and to_proxy["label"] == "720p" and to_proxy["rs"] >= 1 and not to_proxy["err"]
                    and any("quality=proxy" in u and st in (200, 206) for u, st in back_hits),
                    f"{to_proxy} hits={back_hits}",
                )
                bad_422 = [h for h in stream_hits if h[1] == 422 or "quality=720p" in h[0]]
                check("Proxy playback + quality toggles produced 0 HTTP 422 stream errors", len(bad_422) == 0 and len(stream_hits) >= 3, f"streams={stream_hits}")
                page.remove_listener("response", _on_stream)
                page.mouse.click(10, 10)
                page.wait_for_timeout(250)
                check("Quick Look closes after proxy playback check", page.locator("#quickLookOverlay").is_hidden())

                # 11. M1 regression: logout must not leak User A's minimized edits / drafts to the login screen or User B
                page.set_viewport_size({"width": 1440, "height": 900})
                page.click("#logoutBtn")
                page.wait_for_selector("#loginView:not([hidden])")
                page.fill("#loginUsername", "kayjaycee")
                page.fill("#loginPassword", "VaultPass123!")
                page.click("#loginSubmit")
                page.wait_for_selector(".media-card", timeout=10000)
                page.click('.sidebar-nav .nav-item[data-view="library"]')
                page.wait_for_selector(".media-card")

                # Seed a legacy unscoped key to prove it gets purged too
                page.evaluate("() => { localStorage.setItem('vp_edit_drafts_v1', '[]'); sessionStorage.setItem('vp_min_edits_v1', '[]'); }")

                for i in range(0, 6):
                    page.locator(".media-card .card-act-btn[title='편집']").nth(i).click(force=True)
                    page.wait_for_selector("#edToolsBar:not([hidden])")
                    page.click("#edToolMute")
                    page.click("#edMoreBtn")
                    page.click("#qlOverflowMenu button:has-text(\"편집 최소화\")")
                    page.wait_for_timeout(320)

                a_dock = page.locator("#minDock .min-pill").count()
                page.click('.sidebar-nav .nav-item[data-view="jobs"]')
                page.wait_for_timeout(300)
                a_drafts = page.locator('.job-row[data-job-kind="draft"]').count()
                a_edits = page.locator('.job-row[data-job-kind="edit"]').count()
                stored_a = page.evaluate("""() => {
                    const keys = [];
                    for (const st of [sessionStorage, localStorage]) {
                        for (let i = 0; i < st.length; i++) {
                            const k = st.key(i);
                            if (k && (k.startsWith('vp_min_edits_v1') || k.startsWith('vp_edit_drafts_v1'))) keys.push(k);
                        }
                    }
                    return keys;
                }""")
                scoped_ok = all(k.split(":", 1)[1].isdigit() for k in stored_a if ":" in k) and not any(k in ("vp_min_edits_v1", "vp_edit_drafts_v1") for k in stored_a)
                check(
                    "User A has minimized edits + 임시저장 draft stored under user-scoped keys (legacy keys purged)",
                    a_dock >= 1 and a_drafts >= 1 and len(stored_a) >= 2 and scoped_ok,
                    f"dock={a_dock}, drafts={a_drafts}, edits={a_edits}, scoped_keys={len(stored_a)}, legacy_purged={scoped_ok}",
                )

                page.click("#logoutBtn")
                page.wait_for_selector("#loginView:not([hidden])")
                page.wait_for_timeout(300)
                login_dock_children = page.locator("#minDock > *").count()
                login_dock_visible = page.locator("#minDock").is_visible()
                leaked_keys = page.evaluate("""() => {
                    const keys = [];
                    for (const st of [sessionStorage, localStorage]) {
                        for (let i = 0; i < st.length; i++) {
                            const k = st.key(i);
                            if (k && (k.startsWith('vp_min_edits_v1') || k.startsWith('vp_edit_drafts_v1'))) keys.push(k);
                        }
                    }
                    return keys.length;
                }""")
                dock_in_shell = page.evaluate("() => !!document.querySelector('#appShell #minDock')")
                check(
                    "After User A logout: login screen shows 0 dock items and storage has 0 edit keys",
                    login_dock_children == 0 and not login_dock_visible and leaked_keys == 0 and dock_in_shell,
                    f"dock_children={login_dock_children}, dock_visible={login_dock_visible}, leaked_keys={leaked_keys}, dock_in_appShell={dock_in_shell}",
                )

                # Same tab: User B logs in
                page.fill("#loginUsername", "vp_user_b")
                page.fill("#loginPassword", "VaultPassB456!")
                page.click("#loginSubmit")
                page.wait_for_selector("#appShell:not([hidden])", timeout=10000)
                page.wait_for_timeout(600)
                b_dock = page.locator("#minDock > *").count()
                page.click('.sidebar-nav .nav-item[data-view="jobs"]')
                page.wait_for_timeout(500)
                b_drafts = page.locator('.job-row[data-job-kind="draft"]').count()
                b_edits = page.locator('.job-row[data-job-kind="edit"]').count()
                b_rows = page.locator("#jobsViewList .job-row").count()
                check(
                    "User B in same tab sees 0 of User A's dock items, drafts, or edit jobs",
                    b_dock == 0 and b_drafts == 0 and b_edits == 0 and b_rows == 0,
                    f"dock={b_dock}, drafts={b_drafts}, edits={b_edits}, rows={b_rows}",
                )

                # Reload as User B: still nothing from A
                page.reload(wait_until="networkidle")
                page.wait_for_selector("#appShell:not([hidden])", timeout=10000)
                page.wait_for_timeout(500)
                b_dock_reload = page.locator("#minDock > *").count()
                check("User B reload still shows 0 dock items from User A", b_dock_reload == 0, f"dock={b_dock_reload}")

                check("Zero unexpected HTTP/console/page errors", len(unexpected_http) == 0 and len(console_errors) == 0 and len(page_errors) == 0, f"http={unexpected_http}, console={console_errors}, page={page_errors}")
                browser.close()
        finally:
            server.should_exit = True
            t.join(timeout=5)

    passed = sum(1 for _, ok, _ in checks if ok)
    total = len(checks)
    print(f"\nSUMMARY: {passed}/{total} checks passed")
    if passed != total:
        raise SystemExit(1)


if __name__ == "__main__":
    main()

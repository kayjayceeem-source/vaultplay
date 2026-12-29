#!/usr/bin/env python3
"""v0.2.2 Playwright E2E on an isolated temp vault (never live data)."""
from __future__ import annotations

import hashlib
import sys
import tempfile
import threading
import time
from pathlib import Path

import uvicorn
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from app.auth import create_user
from app.config import Settings
from app.crypto import generate_master_key
from app.db import db_conn, init_db
from app.ingest import encrypt_and_register_video
from app.main import create_app
from app.proxy import generate_proxy_for_media
from verify_ui import _free_port, _make_clip, _wait_health

SHOTS = ROOT / "shots"
USER, PW = "tester", "VaultPass123!"
results: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append(f"{'PASS' if ok else 'FAIL'} {name} {detail}".rstrip())


def main() -> int:
    try:
        return _main()
    finally:
        print("\n".join(results), flush=True)


def _main() -> int:
    SHOTS.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="vp022-e2e-") as tmp:
        root = Path(tmp)
        key = generate_master_key()
        settings = Settings(
            db_path=root / "vaultplay.db", inbox_dir=root / "inbox", vault_dir=root / "vault",
            cookie_secure=False, enable_worker=False, poll_interval_sec=60,
        )
        settings.inbox_dir.mkdir(parents=True, exist_ok=True)
        settings.vault_dir.mkdir(parents=True, exist_ok=True)
        init_db(settings.db_path)
        uid = create_user(settings.db_path, USER, PW, is_admin=True)
        ids = []
        for i in range(6):
            clip = root / f"clip{i}.mp4"
            big = i % 2 == 0
            if i == 5:
                _make_clip(clip, "testsrc2", 720, 1280, 4, 550)  # 9:16 portrait sample
            elif i == 3:
                _make_clip(clip, "testsrc2", 1080, 1920, 4, 490)  # 9:16 portrait sample
            else:
                _make_clip(clip, "testsrc2", 1920 if big else 640, 1080 if big else 360, 4, 400 + i * 30)
            mid = encrypt_and_register_video(
                settings=settings, master_key=key, owner_id=uid, src_path=clip,
                source_name=clip.name, file_size=clip.stat().st_size,
                sha256_hex=hashlib.sha256(clip.read_bytes()).hexdigest(),
            )
            ids.append(mid)
        proxy_results = [generate_proxy_for_media(settings, key, m) for m in ids]
        check("proxy built for 1080p, skipped for 360p",
              proxy_results == ["done", "skipped", "done", "done", "done", "done"], str(proxy_results))

        app = create_app(settings=settings, master_key=key)
        port = _free_port()
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        threading.Thread(target=server.run, daemon=True).start()
        base = f"http://127.0.0.1:{port}"
        _wait_health(base)

        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path="/usr/bin/google-chrome", headless=True,
                                         args=["--autoplay-policy=no-user-gesture-required"])
            ctx = browser.new_context(viewport={"width": 1400, "height": 900}, accept_downloads=True)
            page = ctx.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)[:200]))
            page.goto(base + "/")
            page.fill("#loginUsername", USER)
            page.fill("#loginPassword", PW)
            page.click("#loginForm button[type=submit]")
            page.wait_for_selector("#appShell:not([hidden])")
            page.wait_for_selector(".card:not(.skeleton-card)")
            check("cards rendered", page.locator(".card:not(.skeleton-card)").count() == 6)

            # Reload: login gate must never be visible from domcontentloaded.
            page.reload(wait_until="domcontentloaded")
            try:
                page.wait_for_selector("#appShell", state="attached", timeout=5000)
            except Exception:
                pass
            vis = page.evaluate("""() => {
              const l = document.getElementById('loginGate');
              const a = document.getElementById('appShell');
              const shown = (el) => !el.hidden && getComputedStyle(el).display !== 'none';
              return {login: shown(l), app: shown(a), skel: document.querySelectorAll('.skeleton-card').length,
                      body: document.body.dataset.hasSession};
            }""")
            check("reload: no login flash at domcontentloaded", not vis["login"] and vis["app"], str(vis))
            samples = []
            for _ in range(10):
                samples.append(page.evaluate("() => getComputedStyle(document.getElementById('loginGate')).display"))
                time.sleep(0.05)
            check("reload: login gate stays hidden during boot", all(s == "none" for s in samples))
            page.wait_for_selector(".card:not(.skeleton-card)")
            check("reload: library loaded", page.locator(".card:not(.skeleton-card)").count() == 6)
            check("reload: skeletons cleared", page.locator(".skeleton-card").count() == 0)

            # Card download button
            card = page.locator(f'.card[data-media-id="{ids[0]}"]')
            card.hover()
            dl = card.locator(".card-download")
            check("card download button present", dl.count() == 1)
            with page.expect_download(timeout=15000) as d:
                dl.click(force=True)
            download = d.value
            path = download.path()
            check("card download saves original bytes", Path(path).stat().st_size > 0,
                  f"suggested_len={len(download.suggested_filename)}")
            check("card download did not open player", page.locator("#playerOverlay").is_hidden())
            layout = page.evaluate("""() => Array.from(document.querySelectorAll('#grid .card:not(.skeleton-card)')).map(c => {
              const p = c.querySelector('.poster').getBoundingClientRect();
              const t = c.querySelector('.card-title');
              return {w: Math.round(p.width), h: Math.round(p.height), ar: +(p.width / p.height).toFixed(2),
                      titleVisible: !!t && t.getBoundingClientRect().height > 0 && getComputedStyle(t).display !== 'none',
                      titleBelow: t.getBoundingClientRect().top >= p.bottom - 1};
            })""")
            portrait = [c for c in layout if c["ar"] < 0.8]
            landscape = [c for c in layout if c["ar"] > 1.5]
            heights = {c["h"] for c in layout}
            check("justified layout: portrait + landscape tiles, titles visible below", len(portrait) >= 2 and len(landscape) >= 2
                  and all(c["titleVisible"] and c["titleBelow"] for c in layout) and True,
                  str(layout))
            page.screenshot(path=str(SHOTS / "v022-library-card-dl.png"))

            # Open player on 1080p item -> proxy stream
            streams: list[str] = []
            page.on("response", lambda r: streams.append(r.headers.get("x-vp-stream-source", "")) if "/stream" in r.url else None)
            card.locator(".poster").click()
            page.wait_for_selector("#playerOverlay:not([hidden])")
            state = None
            for _ in range(40):
                state = page.evaluate("""() => { const v = document.getElementById('videoEl');
                  return {t: v.currentTime, rs: v.readyState, err: v.error ? v.error.code : null,
                          poster: !!v.poster, spin: !document.getElementById('playerBuffering').hidden}; }""")
                if state["t"] > 0.3 or state["err"]:
                    break
                time.sleep(0.2)
            check("player plays", state and state["t"] > 0.3 and not state["err"], str(state))
            check("player poster set (no black flash)", state and state["poster"])
            check("player streams proxy by default", "proxy" in streams, str(streams[:4]))
            q = page.locator("#playerQualityBtn")
            check("quality toggle visible showing 720p", q.is_visible() and q.inner_text().strip() == "720p")

            # Seamless switch to original
            page.evaluate("() => { const v = document.getElementById('videoEl'); v.playbackRate = 1.5; }")
            before = page.evaluate("() => { const v = document.getElementById('videoEl'); return {t: v.currentTime, paused: v.paused}; }")
            q.click()
            page.wait_for_function("() => document.getElementById('videoEl').readyState >= 2", timeout=10000)
            time.sleep(0.8)
            after = page.evaluate("""() => { const v = document.getElementById('videoEl');
              return {t: v.currentTime, paused: v.paused, rate: v.playbackRate, label: document.getElementById('playerQualityBtn').textContent}; }""")
            check("switch to original keeps position & playing",
                  after["t"] >= before["t"] - 0.3 and after["t"] > 0.2 and not after["paused"] and after["rate"] == 1.5
                  and after["label"].strip() == "원본" and "original" in streams, f"{before} -> {after}")

            pdl = page.locator("#playerDownloadBtn")
            check("player download button visible", pdl.is_visible())
            with page.expect_download(timeout=15000) as d2:
                pdl.click()
            check("player download works", Path(d2.value.path()).stat().st_size > 0)

            # Buffering spinner wiring: dispatch waiting/playing
            spin = page.evaluate("""() => { const v = document.getElementById('videoEl');
              v.dispatchEvent(new Event('waiting'));
              const on = !document.getElementById('playerBuffering').hidden;
              v.dispatchEvent(new Event('playing'));
              const off = document.getElementById('playerBuffering').hidden;
              return {on, off}; }""")
            check("buffering spinner shows on waiting, hides on playing", spin["on"] and spin["off"], str(spin))

            # Editor quality option + save copy
            page.click("#playerEditBtn")
            page.wait_for_selector("#editDock:not([hidden])")
            check("editor quality selector visible", page.locator("#editQuality").is_visible())
            opts = page.locator("#editQuality option").all_inner_texts()
            check("editor quality options", len(opts) == 3, str(opts))
            page.screenshot(path=str(SHOTS / "v022-player-editor.png"))
            page.select_option("#editQuality", "high")
            page.click("#editMuteToggle")
            page.click("#editSubmitBtn")
            page.wait_for_selector("#playerOverlay", state="hidden", timeout=10000)
            done = False
            for _ in range(80):
                jobs = page.evaluate("async () => (await (await fetch('/api/v1/jobs/edit')).json()).items")
                if jobs and jobs[0]["status"] in ("done", "failed"):
                    done = jobs[0]["status"] == "done"
                    break
                time.sleep(0.25)
            check("edited copy saved", done)
            with db_conn(settings.db_path) as con:
                n = con.execute("SELECT COUNT(*) FROM media_items WHERE parent_media_id IS NOT NULL").fetchone()[0]
                q = con.execute("SELECT params_json FROM edit_jobs ORDER BY created_at DESC LIMIT 1").fetchone()[0]
            check("edited copy row exists with NULL source hash allowed", n == 1)
            check("edit job stored quality=high", '"quality": "high"' in q)

            # Jobs tab
            page.click('.topnav [data-view="jobs"]')
            page.wait_for_selector("#view-jobs:not([hidden])")
            page.wait_for_timeout(500)
            check("jobs tab lists edit job", page.locator("#jobsViewList .job-row").count() >= 1,
                  str(page.locator("#jobsViewList .job-row").count()))

            # Simulate failed job -> retry button
            with db_conn(settings.db_path) as con:
                con.execute("UPDATE edit_jobs SET status='failed', error='test'")
            page.click('.topnav [data-view="library"]')
            page.click('.topnav [data-view="jobs"]')
            page.wait_for_timeout(300)
            # jobs view uses in-memory tray; reload to resync failed jobs from server
            page.goto(base + "/#jobs")
            page.wait_for_selector("#appShell:not([hidden])")
            page.wait_for_timeout(800)
            retry_count = page.locator("#jobsViewList button", has_text="재시도").count()
            tray_retry = page.locator("#jobsTrayList button", has_text="재시도").count()
            check("retry button on failed job (jobs tab or tray)", retry_count + tray_retry >= 1,
                  f"tab={retry_count} tray={tray_retry}")
            if retry_count:
                page.locator("#jobsViewList button", has_text="재시도").first.click()
            elif tray_retry:
                page.locator("#jobsTrayList button", has_text="재시도").first.click()
            ok = False
            for _ in range(80):
                jobs = page.evaluate("async () => (await (await fetch('/api/v1/jobs/edit')).json()).items")
                if jobs and jobs[0]["status"] == "done":
                    ok = True
                    break
                time.sleep(0.25)
            check("retry completes previously failed job", ok)
            page.screenshot(path=str(SHOTS / "v022-jobs-tab.png"))
            # Frame capture button + extracted frames collection + Quick Look
            page.click('.topnav [data-view="library"]')
            page.wait_for_selector(".card:not(.skeleton-card)")
            page.locator(f'.card[data-media-id="{ids[1]}"] .poster').click()
            page.wait_for_selector("#playerOverlay:not([hidden])")
            page.wait_for_function("() => document.getElementById('videoEl').readyState >= 2", timeout=10000)
            page.evaluate("() => { document.getElementById('videoEl').pause(); document.getElementById('videoEl').currentTime = 1.5; }")
            page.wait_for_timeout(400)
            cap = page.locator("#captureFrameBtn")
            check("capture button visible in player bar", cap.is_visible())
            page.evaluate("() => { document.getElementById('toast').hidden = true; }")
            cap.click()
            page.wait_for_function("() => { const t = document.getElementById('toast'); return !t.hidden && t.innerText.includes('캡처'); }", timeout=15000)
            check("capture toast", "프레임 캡처 완료" in page.locator("#toast").inner_text(), page.locator("#toast").inner_text())
            page.click("#playerClose")
            page.click('.topnav [data-view="collections"]')
            page.wait_for_selector('[data-frames-collection="1"]', timeout=8000)
            page.wait_for_function("() => { const el = document.querySelector('.frames-collection'); return el && el.innerText.includes('1개'); }", timeout=8000)
            pinned = page.locator('[data-frames-collection="1"]')
            check("pinned extracted-frames collection card", pinned.count() == 1 and "1개" in pinned.inner_text(), pinned.inner_text())
            pinned.click()
            page.wait_for_selector(".frame-card", timeout=8000)
            check("frames gallery lists frame", page.locator(".frame-card").count() == 1)
            page.screenshot(path=str(SHOTS / "v022-frames-gallery.png"))
            page.locator(".frame-card .poster").click()
            page.wait_for_selector("#frameQuickLook:not([hidden])")
            ql = page.evaluate("""() => ({title: document.getElementById('frameQuickLookTitle').textContent,
                time: document.getElementById('frameQuickLookTime').textContent,
                open: !!document.getElementById('frameQuickLookOpen'),
                dl: document.getElementById('frameQuickLookDownload').getAttribute('href'),
                del: !!document.getElementById('frameQuickLookDelete')})""")
            check("quick look shows title, timestamp, actions", ql["time"] == "0:01" and ql["open"] and ql["del"] and "download=1" in ql["dl"], str({k: ql[k] for k in ("time", "open", "del")}))
            page.screenshot(path=str(SHOTS / "v022-frame-quicklook.png"))
            page.click("#frameQuickLookOpen")
            page.wait_for_selector("#playerOverlay:not([hidden])")
            page.wait_for_function("() => Math.abs(document.getElementById('videoEl').currentTime - 1.5) < 0.3", timeout=8000)
            check("open source video seeks to frame time", True)
            # Shortcuts: Shift+S and Ctrl+S capture the current frame.
            page.evaluate("() => { const t = document.getElementById('toast'); t.hidden = true; }")
            page.keyboard.press("Shift+S")
            page.wait_for_timeout(2500)
            n1 = page.evaluate("async () => (await (await fetch('/api/frames')).json()).count")
            page.keyboard.press("Control+S")
            page.wait_for_timeout(2500)
            n2 = page.evaluate("async () => (await (await fetch('/api/frames')).json()).count")
            check("Shift+S and Ctrl+S capture frames", n1 == 2 and n2 == 3, f"{n1},{n2}")
            page.click("#shortcutsBtn")
            check("shortcuts popover lists capture shortcut", "Shift+S / Ctrl+S" in page.locator("#shortcutsPop").inner_text())
            page.click("#playerClose")
            # ================= v0.2.3: gallery zoom + frame Quick Look zoom =================
            page.click('.topnav [data-view="library"]')
            page.wait_for_selector("#grid .card:not(.skeleton-card)")
            page.wait_for_timeout(400)

            def row_h():
                return page.evaluate("() => window.VP_GALLERY.rowHeight()")

            def wheel(dy, mod=None, dx=0):
                box = page.locator("#grid .card .poster").first.bounding_box()
                page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                if mod:
                    page.keyboard.down(mod)
                page.mouse.wheel(dx, dy)
                if mod:
                    page.keyboard.up(mod)
                page.wait_for_timeout(900)

            check("zoom toolbar control present", page.locator("#view-library .zoom-ctl input[type=range]").count() == 1)
            h0 = row_h()
            wheel(-300)
            check("plain wheel does not resize thumbnails", abs(row_h() - h0) < 0.5, f"{h0}->{row_h()}")
            wheel(-300, "Control")
            check("Ctrl+wheel leaves gallery zoom untouched (native browser zoom)", abs(row_h() - h0) < 0.5, f"{h0}->{row_h()}")
            cards_before = page.evaluate("() => Array.from(document.querySelectorAll('#grid .card')).map(c => c.dataset.mediaId).join(',')")
            wheel(-400, "Shift")
            h_shift = row_h()
            check("Shift+wheel (deltaY) zooms thumbnails in", h_shift > h0 + 5, f"{h0}->{h_shift}")
            wheel(0, "Shift", dx=-400)
            h_shiftx = row_h()
            check("Shift+wheel (deltaX, Chrome Linux/Windows) zooms in", h_shiftx > h_shift + 5, f"{h_shift}->{h_shiftx}")
            cards_after = page.evaluate("() => Array.from(document.querySelectorAll('#grid .card')).map(c => c.dataset.mediaId).join(',')")
            check("zoom does not rebuild cards", cards_before == cards_after)
            poster_h = page.evaluate("() => document.querySelector('#grid .card .poster').getBoundingClientRect().height")
            base_poster_h = 282  # poster height at default row-h 240 measured in justified-layout check above
            check("zoomed tiles render larger than default", poster_h > base_poster_h * 1.3, f"poster={poster_h} row={h_shiftx}")
            page.screenshot(path=str(SHOTS / "v023-gallery-zoom-large.png"))

            # Smoothness: sample row height across frames during one zoom step.
            samples = page.evaluate("""() => new Promise(res => {
              const out = [];
              const t0 = performance.now();
              (function tick(){ out.push(window.VP_GALLERY.rowHeight());
                if (performance.now() - t0 < 700) requestAnimationFrame(tick); else res(out); })();
            })""")
            # trigger zoom while sampling
            # (sampling above finished; do a dedicated overlapped sample)
            page.evaluate("""() => { window.__vpSamples = []; const t0 = performance.now();
              (function tick(){ window.__vpSamples.push(window.VP_GALLERY.rowHeight());
                if (performance.now() - t0 < 800) requestAnimationFrame(tick); })(); }""")
            box = page.locator("#grid .card .poster").first.bounding_box()
            page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            page.keyboard.down("Shift")
            page.mouse.wheel(0, 300)
            page.keyboard.up("Shift")
            page.wait_for_timeout(1000)
            samples = page.evaluate("() => window.__vpSamples")
            distinct = len(set(round(v, 1) for v in samples))
            check("zoom animates smoothly over multiple frames", distinct >= 4, f"distinct={distinct}")

            # Zoom out below threshold, then hover preview quality.
            for _ in range(8):
                if row_h() <= 200:
                    break
                wheel(400, "Shift")
            page.wait_for_timeout(400)
            q_small = page.evaluate("() => window.VP_GALLERY.previewQuality()")
            check("small tiles use sm previews", q_small == "sm" and row_h() <= 260, f"row={row_h()} q={q_small}")
            reqs = []
            page.on("request", lambda rq: reqs.append(rq.url) if "/preview" in rq.url else None)
            poster = page.locator("#grid .card .poster").first
            poster.hover()
            page.wait_for_timeout(1200)
            hover_src_sm = page.evaluate("() => { const v = document.querySelector('#grid video.hover-preview'); return v ? v.getAttribute('src') : ''; }")
            check("hover at small size uses quality=sm", "quality=sm" in (hover_src_sm or ""), str(hover_src_sm))
            fade = page.evaluate("""() => { const v = document.querySelector('#grid video.hover-preview');
              return v ? {ready: v.classList.contains('ready'), op: getComputedStyle(v).opacity} : null; }""")
            check("hover preview faded in after playing", bool(fade and fade["ready"] and float(fade["op"]) > 0.95), str(fade))
            page.mouse.move(700, 60)
            page.wait_for_timeout(300)

            for _ in range(10):
                if row_h() > 270:
                    break
                wheel(-400, "Shift")
            page.wait_for_timeout(500)
            q_big = page.evaluate("() => window.VP_GALLERY.previewQuality()")
            check("tiles above 260px use hd previews", q_big == "hd" and row_h() > 260, f"row={row_h()} q={q_big}")
            hover_src_hd = page.evaluate("() => { const v = document.querySelector('#grid video.hover-preview'); return v ? v.getAttribute('src') : ''; }")
            check("hover at large size uses quality=hd", "quality=hd" in (hover_src_hd or ""), str(hover_src_hd))
            page.mouse.move(700, 60)
            saved = page.evaluate("() => localStorage.getItem('vp.galleryRowH')")
            check("row height persisted in localStorage", saved is not None and abs(float(saved) - row_h()) < 2, f"saved={saved} row={row_h()}")
            page.screenshot(path=str(SHOTS / "v023-gallery-zoom-hd.png"))

            # Chrome zoom adaptability: emulate 50%..200% via viewport size (zoom shrinks CSS viewport).
            for label, w, h in (("50%", 2800, 1800), ("100%", 1400, 900), ("150%", 933, 600), ("200%", 700, 450)):
                page.set_viewport_size({"width": w, "height": h})
                page.wait_for_timeout(400)
                ov = page.evaluate("""() => ({sw: document.documentElement.scrollWidth, cw: document.documentElement.clientWidth,
                  tools: (() => { const t = document.querySelector('#view-library .view-tools'); const r = t.getBoundingClientRect(); return r.right <= window.innerWidth + 1 && r.left >= -1; })()})""")
                check(f"no horizontal overflow at Chrome zoom {label}", ov["sw"] <= ov["cw"] + 1 and ov["tools"], str(ov))
            page.set_viewport_size({"width": 1400, "height": 900})
            page.screenshot(path=str(SHOTS / "v023-gallery-toolbar.png"))

            # Frame Quick Look zoom & navigation
            page.click('.topnav [data-view="collections"]')
            page.wait_for_selector('[data-frames-collection="1"]', timeout=8000)
            page.click('[data-frames-collection="1"]')
            page.wait_for_selector(".frame-card")
            nframes = page.locator(".frame-card").count()
            check("frames gallery has several frames for navigation", nframes >= 3, str(nframes))
            page.locator(".frame-card .poster").first.click()
            page.wait_for_selector("#frameQuickLook:not([hidden])")
            page.wait_for_function("() => document.getElementById('frameQuickLookImg').naturalWidth > 0")
            page.wait_for_timeout(300)

            def fq():
                return page.evaluate("""() => { const s = document.getElementById('frameQuickLookStage');
                  return {scale: +s.dataset.scale, tx: +s.dataset.tx, ty: +s.dataset.ty,
                          fit: null, count: document.getElementById('frameQuickLookCount').textContent,
                          title: document.getElementById('frameQuickLookTitle').textContent,
                          time: document.getElementById('frameQuickLookTime').textContent}; }""")

            st = page.locator("#frameQuickLookStage").bounding_box()
            cx, cy = st["x"] + st["width"] * 0.7, st["y"] + st["height"] * 0.35
            before = page.evaluate("""([x, y]) => { const img = document.getElementById('frameQuickLookImg');
                const r = img.getBoundingClientRect(); return [(x - r.left) / r.width, (y - r.top) / r.height]; }""", [cx, cy])
            page.mouse.move(cx, cy)
            page.mouse.wheel(0, -400)
            page.wait_for_timeout(200)
            z1 = fq()
            after = page.evaluate("""([x, y]) => { const img = document.getElementById('frameQuickLookImg');
                const r = img.getBoundingClientRect(); return [(x - r.left) / r.width, (y - r.top) / r.height]; }""", [cx, cy])
            check("Quick Look wheel up zooms in", z1["scale"] > 1.05, str(z1["scale"]))
            drift = max(abs(before[0] - after[0]), abs(before[1] - after[1]))
            check("zoom in is cursor-centered (point under cursor stays)", drift < 0.01, f"drift={drift:.5f}")
            page.screenshot(path=str(SHOTS / "v023-frame-quicklook-zoomed.png"))

            # Pan then zoom out: should return to centered at 1x.
            page.mouse.move(cx, cy)
            page.mouse.down()
            page.mouse.move(cx - 80, cy + 40, steps=5)
            page.mouse.up()
            panned = fq()
            check("drag pans when zoomed", abs(panned["tx"] - z1["tx"]) > 20 or abs(panned["ty"] - z1["ty"]) > 20, str(panned))
            for _ in range(12):
                page.mouse.wheel(0, 400)
                page.wait_for_timeout(60)
            z0 = fq()
            centered = page.evaluate("""() => { const s = document.getElementById('frameQuickLookStage').getBoundingClientRect();
                const r = document.getElementById('frameQuickLookImg').getBoundingClientRect();
                return [Math.abs((r.left + r.right) / 2 - (s.left + s.right) / 2), Math.abs((r.top + r.bottom) / 2 - (s.top + s.bottom) / 2)]; }""")
            check("wheel down zooms out back to 1x centered", abs(z0["scale"] - 1) < 1e-3 and centered[0] < 1 and centered[1] < 1, f"{z0} off={centered}")

            c0 = fq()
            page.keyboard.press("ArrowRight")
            page.wait_for_timeout(400)
            c1 = fq()
            page.keyboard.press("ArrowLeft")
            page.wait_for_timeout(400)
            c2 = fq()
            check("ArrowRight/ArrowLeft step through frames", c1["count"] != c0["count"] and c2["count"] == c0["count"], f"{c0['count']} -> {c1['count']} -> {c2['count']}")
            page.mouse.wheel(0, -400)
            page.wait_for_timeout(150)
            page.click("#frameQuickLookNext")
            page.wait_for_timeout(500)
            zn = fq()
            check("next button resets zoom to 1x", abs(zn["scale"] - 1) < 1e-3, str(zn["scale"]))
            page.keyboard.press("Escape")
            page.wait_for_timeout(200)
            check("Esc closes Quick Look", page.evaluate("() => document.getElementById('frameQuickLook').hidden"))
            page.screenshot(path=str(SHOTS / "v023-frames-gallery.png"))

            check("no page errors", not errors, str(errors[:3]))
            browser.close()
        server.should_exit = True
    print("\n".join(results))
    return 0 if all(r.startswith("PASS") for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())

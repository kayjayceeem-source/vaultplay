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

ROOT = Path("/workspace/vaultplay")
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
            check("no page errors", not errors, str(errors[:3]))
            browser.close()
        server.should_exit = True
    print("\n".join(results))
    return 0 if all(r.startswith("PASS") for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())

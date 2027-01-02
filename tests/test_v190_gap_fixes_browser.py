"""Browser checks for v1.9.0 gap fixes, on an isolated temp instance.

- Studio preview loads a clip saved without stream_url (it used to stay black).
- The Shorts nav (the sidebar/bottom item; there is no separate "sources" view) opens Shorts.
- Every timed-transition option is fully visible without scrolling at 3 viewports.
- On the phone the Studio title keeps its full value and ellipsis, the preview has a real height, and a toast
  does not overlap any visible control.
"""
from __future__ import annotations

import subprocess
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from playwright.sync_api import sync_playwright

from app.auth import create_user
from app.config import Settings
from app.crypto import generate_master_key
from app.db import init_db
from app.ffmpeg_bin import ffmpeg_bin
from app.main import create_app
from tests.test_v172_firstload_browser import _free_port

VIEWPORTS = [
    ("phone", {"width": 390, "height": 844}, 1),
    ("scale200", {"width": 960, "height": 540}, 2),
    ("uhd", {"width": 3840, "height": 2160}, 1),
]


def _video(path: Path, color: str) -> None:
    subprocess.run(
        [ffmpeg_bin(), "-hide_banner", "-v", "error", "-y",
         "-f", "lavfi", "-i", f"color=c={color}:s=640x360:r=24:d=2",
         "-f", "lavfi", "-i", f"anullsrc=r=48000:cl=stereo:d=2",
         "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-shortest", str(path)],
        check=True,
    )


@pytest.fixture()
def studio_server(tmp_path: Path):
    cfg = Settings(
        db_path=tmp_path / "vp.db", inbox_dir=tmp_path / "inbox", vault_dir=tmp_path / "vault",
        tmp_dir=tmp_path / "tmp", cookie_secure=False, enable_worker=False,
        ytdlp_python=tmp_path / "ytdlp" / "python", ytdlp_auto_update_interval_sec=0,
    )
    init_db(cfg.db_path)
    create_user(cfg.db_path, "tester", "Password123!", is_admin=True)
    app = create_app(settings=cfg, master_key=generate_master_key())
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            import urllib.request
            urllib.request.urlopen(base + "/healthz", timeout=1)
            break
        except Exception:
            time.sleep(0.1)
    yield base, tmp_path
    server.should_exit = True
    thread.join(timeout=5)


def _login_and_seed(ctx, base: str, tmp: Path) -> None:
    page = ctx.new_page()
    page.goto(base, wait_until="networkidle")
    csrf = page.evaluate(
        """async () => {
          const r = await fetch('/api/auth/login', {method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({username: 'tester', password: 'Password123!'})});
          return (await r.json()).csrf_token || '';
        }"""
    )
    ids = []
    for name, color in (("a.mp4", "0x00ff00"), ("b.mp4", "0x1d4ed8")):
        vp = tmp / name
        _video(vp, color)
        up = ctx.request.post(
            base + "/api/v1/media/upload", headers={"X-CSRF-Token": csrf},
            multipart={"file": {"name": name, "mimeType": "video/mp4", "buffer": vp.read_bytes()}},
        )
        assert up.ok, up.text()
    items = ctx.request.get(base + "/api/v1/media").json()["items"]
    ids = [it["id"] for it in items]
    # Deliberately omit stream_url: older or imported states can lack it.
    clips = [
        {"uid": f"c{i}", "media_id": mid, "title": f"Clip {i}", "in_sec": 0, "out_sec": 2,
         "duration": 2, "transition": "cut", "transition_duration": 0}
        for i, mid in enumerate(ids[:2])
    ]
    proj = ctx.request.post(
        base + "/api/v1/studio/projects/from-state", headers={"X-CSRF-Token": csrf},
        data={"state": {"title": "Synthetic v1.9 Test", "aspect_ratio": "16:9", "fill_mode": "blur",
                        "clips": clips, "audio_clips": [], "overlays": []}},
    )
    assert proj.ok, proj.text()
    page.close()


def _open_studio(page, base: str) -> None:
    page.goto(base, wait_until="networkidle")
    page.wait_for_selector(".media-card", timeout=15000)
    page.evaluate("""() => {
      const b = Array.from(document.querySelectorAll('[data-view="studio"]')).find(x => x.getBoundingClientRect().width > 0);
      if (b) b.click();
    }""")
    page.wait_for_timeout(800)
    page.evaluate("""() => {
      const b = Array.from(document.querySelectorAll('button')).find(x => (x.textContent || '').trim() === '열기' && x.getBoundingClientRect().width > 0);
      if (b) b.click();
    }""")
    page.wait_for_selector("#stPreviewVideoA", state="attached", timeout=10000)
    page.wait_for_timeout(1200)


def test_studio_preview_transitions_phone_layout_and_toasts(studio_server):
    base, tmp = studio_server
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path="/usr/bin/google-chrome" if Path("/usr/bin/google-chrome").exists() else None)
        seed = browser.new_context()
        _login_and_seed(seed, base, tmp)
        storage = seed.storage_state()
        seed.close()

        for label, vp, dpr in VIEWPORTS:
            ctx = browser.new_context(viewport=vp, device_scale_factor=dpr, storage_state=storage)
            page = ctx.new_page()

            # Shorts nav opens the Shorts view, same as v1.8.0.
            page.goto(base, wait_until="networkidle")
            page.wait_for_selector(".media-card", timeout=15000)
            assert page.locator('[data-view="sources"]').count() == 0
            page.evaluate("""() => {
              const b = Array.from(document.querySelectorAll('[data-view="shorts"]')).find(x => x.getBoundingClientRect().width > 0);
              if (b) b.click();
            }""")
            page.wait_for_timeout(700)
            active = page.evaluate("""() => Array.from(document.querySelectorAll('.nav-item.active, .mobile-nav-item.active')).map(b => b.dataset.view)""")
            assert "shorts" in active, (label, active)

            _open_studio(page, base)
            video = page.evaluate("""() => {
              const v = document.querySelector('#stPreviewVideoA');
              const c = document.createElement('canvas'); c.width = 4; c.height = 4;
              const g = c.getContext('2d'); g.drawImage(v, 0, 0, 4, 4);
              return {src: v.currentSrc, ready: v.readyState, w: v.videoWidth, px: Array.from(g.getImageData(2, 2, 1, 1).data)};
            }""")
            assert "/stream" in video["src"], (label, video)
            assert video["ready"] >= 2 and video["w"] > 0, (label, video)
            assert max(video["px"][:3]) > 150, (label, video)  # a decoded frame, not a black preview

            if label == "phone":
                layout = page.evaluate("""() => {
                  const t = document.querySelector('.st-title-input');
                  const stage = document.querySelector('.st-nle-stage').getBoundingClientRect();
                  const timeline = document.querySelector('.st-nle-timeline').getBoundingClientRect();
                  const toolbar = document.querySelector('.st-nle-toolbar').getBoundingClientRect();
                  const nav = document.querySelector('.mobile-nav, #mobileNav');
                  const navTop = nav ? nav.getBoundingClientRect().top : window.innerHeight;
                  return {title: t.value, titleTooltip: t.title, titleWidth: t.getBoundingClientRect().width,
                              titleOverflow: getComputedStyle(t).textOverflow, stageH: stage.height,
                          timelineH: timeline.height, toolbarBottom: toolbar.bottom, navTop: navTop};
                }""")
                # v1.9.1 puts the phone title in one row with the controls; long titles end in an ellipsis.
                assert layout["title"] == "Synthetic v1.9 Test", layout
                assert layout["titleTooltip"] == "Synthetic v1.9 Test", layout
                assert layout["titleWidth"] >= 100, layout
                assert layout["titleOverflow"] == "ellipsis", layout
                assert layout["stageH"] >= 220, layout
                assert layout["timelineH"] >= 120, layout
                assert layout["toolbarBottom"] <= layout["navTop"] + 1, layout

                page.evaluate("""() => document.dispatchEvent(new CustomEvent('vp:toast', {detail: {message: '비디오 오버레이를 추가했습니다'}}))""")
                page.wait_for_timeout(200)
                page.click("#stTransPopBtn")
                page.wait_for_timeout(500)
                hits = page.evaluate("""() => {
                  const t = document.querySelector('#toastStack .toast');
                  if (!t) return ['no toast'];
                  const tr = t.getBoundingClientRect();
                  const out = [];
                  for (const el of document.querySelectorAll("button, input, select, a[href], [role='button']")) {
                    if (t.contains(el)) continue;
                    const r = el.getBoundingClientRect();
                    if (r.width < 2 || r.height < 2) continue;
                    if (r.left < tr.right && r.right > tr.left && r.top < tr.bottom && r.bottom > tr.top) out.push((el.textContent || '').trim().slice(0, 20));
                  }
                  return out;
                }""")
                assert hits == [], hits
            else:
                page.click("#stTransPopBtn")
                page.wait_for_selector(".st-trans-popover", timeout=5000)
                page.wait_for_timeout(300)

            trans = page.evaluate("""() => {
              const pop = document.querySelector('.st-trans-popover');
              const pr = pop.getBoundingClientRect();
              const opts = Array.from(pop.querySelectorAll('.st-trans-opt'));
              const clipped = opts.filter(o => {
                const r = o.getBoundingClientRect();
                return r.top < pr.top - 1 || r.bottom > pr.bottom + 1 || r.top < 0 || r.bottom > window.innerHeight;
              }).length;
              return {count: opts.length, clipped, scrolls: pop.scrollHeight > pop.clientHeight + 1,
                      popBottom: pr.bottom, vh: window.innerHeight};
            }""")
            assert trans["count"] == 8, (label, trans)
            assert trans["clipped"] == 0 and not trans["scrolls"], (label, trans)
            assert trans["popBottom"] <= trans["vh"] + 1, (label, trans)
            ctx.close()
        browser.close()


def test_first_open_of_lazy_overlay_menu_stays_in_viewport(studio_server):
    base, tmp = studio_server
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path="/usr/bin/google-chrome" if Path("/usr/bin/google-chrome").exists() else None)
        ctx = browser.new_context(viewport={"width": 1280, "height": 800})
        _login_and_seed(ctx, base, tmp)
        page = ctx.new_page()
        _open_studio(page, base)

        for attempt in ("first", "reopen"):
            page.click("#stOverlayPopBtn")
            page.wait_for_selector('[data-testid="studio-overlay-menu-tools"]', timeout=6000)
            page.wait_for_timeout(300)
            rect = page.evaluate("""() => {
              const r = document.querySelector('[data-testid="studio-overlay-menu"]').getBoundingClientRect();
              return {top: r.top, bottom: r.bottom, left: r.left, right: r.right,
                      vw: window.innerWidth, vh: window.innerHeight};
            }""")
            assert rect["top"] >= 0 and rect["bottom"] <= rect["vh"] + 1, (attempt, rect)
            assert rect["left"] >= 0 and rect["right"] <= rect["vw"] + 1, (attempt, rect)
            if attempt == "first":
                page.click("#stOverlayPopBtn")
                page.wait_for_selector('[data-testid="studio-overlay-menu"]', state="detached", timeout=5000)

        page.click('[data-testid="st-emoji-sticker-fire"]', timeout=5000)
        page.wait_for_selector('[data-testid="studio-image-overlay-box"]', timeout=8000)
        browser.close()

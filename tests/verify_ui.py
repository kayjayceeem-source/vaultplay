"""Playwright E2E + visual screenshot verification against a live VaultPlay server."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import uvicorn
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.auth import create_user
from app.config import Settings
from app.crypto import generate_master_key
from app.db import init_db
from app.main import create_app

SHOTS_DIR = ROOT / "shots"

SYNTHETIC_CLIPS = [
    ("TechLab - 홈서버 전력 최적화 가이드.mp4", "testsrc2", 1280, 720, 6, 440),
    ("CinemaNote - 4K 야경 타임랩스 컬러그레이딩.mp4", "smptebars", 1280, 720, 6, 520),
    ("DevDoro - SQLite WAL 동시성 구조 해설.mp4", "mandelbrot", 640, 360, 6, 330),
    ("AutoDrive - 주말 국도 드라이브 대시캠.mp4", "rgbtestsrc", 1280, 720, 6, 390),
    ("AudioCraft - 앰비언트 신스 사운드 디자인.mp4", "pal100bars", 640, 360, 6, 490),
    ("DesignOS - macOS Quick Look 인터랙션 분석.mp4", "life", 1280, 720, 6, 600),
]

GEOM_JS = """
() => {
  const bad = [];
  for (const el of document.querySelectorAll('button')) {
    const st = getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden') continue;
    const r = el.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) continue;
    const rad = parseFloat(st.borderTopLeftRadius) || 0;
    const minSide = Math.min(r.width, r.height);
    if (rad < minSide * 0.4) {
      bad.push({ text: (el.textContent || '').trim().slice(0, 20), cls: el.className, rad, w: Math.round(r.width), h: Math.round(r.height) });
    }
  }
  return bad;
}
"""


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_clip(out_path: Path, source: str, w: int, h: int, dur: int, freq: int) -> None:
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", f"{source}=size={w}x{h}:rate=24",
        "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={dur}",
        "-t", str(dur),
        "-shortest",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "64k",
        "-movflags", "+faststart",
        str(out_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed for {out_path.name}: {proc.stderr}")


def _wait_health(base_url: str, timeout: float = 10.0) -> None:
    import urllib.request
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/healthz", timeout=1.0) as resp:
                if resp.status == 200:
                    return
        except Exception:
            time.sleep(0.1)
    raise RuntimeError("Server failed to start within timeout")


def main() -> int:
    SHOTS_DIR.mkdir(parents=True, exist_ok=True)
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: object = "") -> None:
        checks.append((name, bool(ok), str(detail)))
        status = "PASS" if ok else "FAIL"
        print(f"[{status}] {name}" + (f" ({detail})" if detail != "" else ""))

    with tempfile.TemporaryDirectory(prefix="vp-e2e-") as tmp:
        root = Path(tmp)
        settings = Settings(
            db_path=root / "vaultplay.db",
            inbox_dir=root / "inbox",
            vault_dir=root / "vault",
            poll_interval_sec=60.0,
            stable_checks=1,
            cookie_secure=False,
            enable_worker=False,
        )
        init_db(settings.db_path)
        create_user(settings.db_path, "kayjaycee", "VaultPass123!", is_admin=True)
        master_key = generate_master_key()
        app = create_app(settings=settings, master_key=master_key)

        # Generate 6 synthetic clips + 1 corrupt file and ingest via real worker.
        for fname, src, w, h, dur, freq in SYNTHETIC_CLIPS:
            _make_clip(settings.inbox_dir / fname, src, w, h, dur, freq)
        (settings.inbox_dir / "BrokenStream - 손상된 테스트 파일.mp4").write_bytes(b"corrupt-mp4" * 40)

        ingested = app.state.ingest_worker.scan_once()
        check("seeded 6 synthetic videos via real LFMEv2 ingest", len(ingested) == 6, len(ingested))
        check(
            "corrupt file preserved in inbox",
            (settings.inbox_dir / "BrokenStream - 손상된 테스트 파일.mp4").exists(),
        )

        # Pre-seed 2 collections and tags using TestClient (real API + CSRF).
        from fastapi.testclient import TestClient
        with TestClient(app) as tc:
            csrf = tc.post(
                "/api/auth/login",
                json={"username": "kayjaycee", "password": "VaultPass123!"},
            ).json()["csrf_token"]
            hdr = {"X-CSRF-Token": csrf}
            c1 = tc.post("/api/collections", json={"name": "주말 몰아보기", "description": "기술 & 디자인"}, headers=hdr).json()
            c2 = tc.post("/api/collections", json={"name": "영상 레퍼런스", "description": "컬러·인터랙션"}, headers=hdr).json()
            for mid in ingested[:3]:
                tc.post(f"/api/collections/{c1['id']}/items", json={"media_id": mid}, headers=hdr)
            for mid in ingested[3:]:
                tc.post(f"/api/collections/{c2['id']}/items", json={"media_id": mid}, headers=hdr)
            tc.patch(f"/api/media/{ingested[0]}", json={"favorite": True, "tags": ["홈서버", "최적화"]}, headers=hdr)
            tc.patch(f"/api/media/{ingested[1]}", json={"tags": ["4K", "컬러"]}, headers=hdr)
            tc.put(f"/api/media/{ingested[0]}/progress", json={"position_sec": 2.4, "duration_sec": 6.0}, headers=hdr)

        port = _free_port()
        base_url = f"http://127.0.0.1:{port}"
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
        server = uvicorn.Server(config)
        srv_thread = threading.Thread(target=server.run, daemon=True)
        srv_thread.start()
        _wait_health(base_url)

        console_errors: list[str] = []
        page_errors: list[str] = []
        external_reqs: list[str] = []
        range_206_hits: list[str] = []

        def attach(page) -> None:
            page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
            page.on("pageerror", lambda e: page_errors.append(str(e)))
            page.on("request", lambda r: external_reqs.append(r.url) if not r.url.startswith(base_url) and not r.url.startswith("data:") and not r.url.startswith("blob:") else None)
            page.on("response", lambda r: range_206_hits.append(r.url) if r.status == 206 and "/stream" in r.url else None)

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(
                    executable_path="/usr/bin/google-chrome",
                    args=["--force-color-profile=srgb"],
                )

                # ===== Desktop 1440x900 =====
                ctx = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1)
                page = ctx.new_page()
                attach(page)

                page.goto(base_url)
                page.wait_for_selector("#loginGate:not([hidden])")
                check("unauth shows login gate", page.locator("#loginGate").is_visible())
                check("unauth hides app shell & zero cards", page.locator("#grid .card").count() == 0)
                page.screenshot(path=str(SHOTS_DIR / "01-login-light.png"))

                # Login
                page.fill("#loginUsername", "kayjaycee")
                page.fill("#loginPassword", "VaultPass123!")
                page.click("#loginSubmit")
                page.wait_for_selector("#appShell:not([hidden])")
                page.wait_for_selector("#grid .card")
                page.wait_for_timeout(500)

                n_cards = page.locator("#grid .card").count()
                check("desktop grid renders 6 cards", n_cards == 6, n_cards)

                thumbs_ok = page.evaluate(
                    "() => Array.from(document.querySelectorAll('#grid .poster img')).every(i => i.complete && i.naturalWidth > 0)"
                )
                check("all encrypted thumbnails loaded (naturalWidth > 0)", thumbs_ok)

                bad_geom = page.evaluate(GEOM_JS)
                check("desktop pill/circle button geometry", len(bad_geom) == 0, bad_geom[:4])

                ov = page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")
                check("desktop grid no horizontal overflow", ov)

                page.screenshot(path=str(SHOTS_DIR / "02-desktop-grid-light.png"))

                # Dark mode
                page.click("#themeToggle")
                page.wait_for_timeout(200)
                check("dark theme active", page.evaluate("document.documentElement.dataset.theme") == "dark")
                page.screenshot(path=str(SHOTS_DIR / "03-desktop-grid-dark.png"))

                # Cinema player + Range 206 streaming
                page.locator("#grid .card .poster").first.click()
                page.wait_for_selector("#playerOverlay:not([hidden])")
                page.wait_for_function("() => document.getElementById('videoEl').readyState >= 2", timeout=10000)
                ready_state = page.evaluate("() => document.getElementById('videoEl').readyState")
                check("cinema player video.readyState >= 2", ready_state >= 2, ready_state)

                # Skip +10s (clamped to duration) and speed cycle
                page.click("#speedBtn")
                check("speed cycled to 1.25x", page.locator("#speedBtn").text_content() == "1.25x")
                page.click("#skipFwdBtn")
                page.click("#playerQueueBtn")
                page.wait_for_selector("#queueDrawer:not([hidden])")
                page.wait_for_timeout(300)
                page.screenshot(path=str(SHOTS_DIR / "04-desktop-cinema-player.png"))
                check("Range 206 streaming requests observed", len(range_206_hits) >= 1, len(range_206_hits))

                # Speed toast is visible while the player is open, then must vanish on close.
                toast_before = page.evaluate(
                    "() => { const t = document.getElementById('toast'); return !t.hidden && t.textContent; }"
                )
                check("speed toast visible before closing player", toast_before == "재생 속도 1.25x", toast_before)

                page.click("#playerClose")
                page.wait_for_selector("#playerOverlay", state="hidden")
                toast_after = page.evaluate(
                    "() => { const t = document.getElementById('toast'); return { hidden: t.hidden, text: t.textContent }; }"
                )
                check(
                    "speed toast gone immediately after closing player",
                    toast_after["hidden"] and "재생 속도" not in toast_after["text"],
                    toast_after,
                )

                # Switch back to light for collections & ingest shots
                page.click("#themeToggle")
                page.wait_for_timeout(150)

                # Collections view
                page.click(".topnav [data-view='collections']")
                page.wait_for_selector("#collectionsGrid .col-card")
                page.wait_for_timeout(300)
                check("collections rendered", page.locator("#collectionsGrid .col-card").count() == 2)
                check(
                    "no leftover player toast on collections view (05)",
                    page.evaluate("() => document.getElementById('toast').hidden"),
                )
                page.screenshot(path=str(SHOTS_DIR / "05-desktop-collections.png"))

                # Ingest queue view
                page.click(".topnav [data-view='ingest']")
                page.wait_for_selector("#ingestList .list-row")
                page.wait_for_timeout(300)
                check("ingest queue shows done + failed jobs", page.locator("#ingestList .list-row").count() == 7)
                ingest_text = page.locator("#view-ingest").inner_text()
                leaked = [p for p in ("/tmp/", "/mnt/", "/home/") if p in ingest_text]
                check(
                    "ingest errors show filename + reason without server paths",
                    not leaked and "BrokenStream - 손상된 테스트 파일.mp4" in ingest_text,
                    leaked or "ok",
                )
                toast_on_ingest = page.evaluate("() => document.getElementById('toast').hidden")
                check("no leftover player toast on ingest view (06)", toast_on_ingest)
                page.screenshot(path=str(SHOTS_DIR / "06-desktop-ingest.png"))

                # Search & sort check
                page.click(".topnav [data-view='library']")
                page.fill("#searchInput", "SQLite")
                page.wait_for_timeout(350)
                check("search filters to 1 matching clip", page.locator("#grid .card").count() == 1)
                page.click("#searchClear")
                page.wait_for_timeout(300)

                # Logout returns to login gate
                page.click("#logoutBtn")
                page.wait_for_selector("#loginGate:not([hidden])")
                check("logout returns to login gate", page.locator("#loginGate").is_visible())
                ctx.close()

                # ===== Mobile 390x844 =====
                mctx = browser.new_context(
                    viewport={"width": 390, "height": 844},
                    device_scale_factor=2,
                    has_touch=True,
                )
                mpage = mctx.new_page()
                attach(mpage)
                mpage.goto(base_url)
                mpage.fill("#loginUsername", "kayjaycee")
                mpage.fill("#loginPassword", "VaultPass123!")
                mpage.click("#loginSubmit")
                mpage.wait_for_selector("#grid .card")
                mpage.wait_for_timeout(500)

                mov = mpage.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")
                check("mobile grid no horizontal overflow", mov)
                mpage.screenshot(path=str(SHOTS_DIR / "07-mobile-grid-light.png"))

                # Mobile player (dark theme) + shortcuts button hidden
                mpage.click("#themeToggle")
                mpage.locator("#grid .card .poster").first.click()
                mpage.wait_for_selector("#playerOverlay:not([hidden])")
                mpage.wait_for_function("() => document.getElementById('videoEl').readyState >= 2", timeout=10000)
                mpage.wait_for_timeout(300)
                shortcuts_vis = mpage.locator("#shortcutsBtn").is_visible()
                check("mobile hides desktop-only shortcuts button", not shortcuts_vis)
                mpage.screenshot(path=str(SHOTS_DIR / "08-mobile-player-dark.png"))
                mctx.close()

                browser.close()
        finally:
            server.should_exit = True
            srv_thread.join(timeout=5.0)

    check("zero console errors", len(console_errors) == 0, console_errors[:3])
    check("zero page errors", len(page_errors) == 0, page_errors[:3])
    check("zero external requests", len(external_reqs) == 0, external_reqs[:3])

    failed = [c for c in checks if not c[1]]
    print(f"\nSUMMARY: {len(checks) - len(failed)}/{len(checks)} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

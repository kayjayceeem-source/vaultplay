"""Playwright E2E + visual screenshot verification for VaultPlay v0.2.0."""

from __future__ import annotations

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
        print(f"[{status}] {name}" + (f" ({detail})" if detail != "" else ""), flush=True)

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
            ingest_workers=4,
            edit_workers=4,
        )
        init_db(settings.db_path)
        create_user(settings.db_path, "kayjaycee", "VaultPass123!", is_admin=True)
        master_key = generate_master_key()
        app = create_app(settings=settings, master_key=master_key)

        for fname, src, w, h, dur, freq in SYNTHETIC_CLIPS:
            _make_clip(settings.inbox_dir / fname, src, w, h, dur, freq)
        ingested = app.state.ingest_worker.scan_once()
        check("seeded 6 synthetic videos via concurrent LFMEv2 ingest", len(ingested) == 6, len(ingested))

        # Pre-seed 1 collection & 1 extra clip file for direct upload test
        upload_file = root / "DirectUpload - 댄스 연습.mp4"
        _make_clip(upload_file, "testsrc2", 640, 360, 3, 700)

        from fastapi.testclient import TestClient
        with TestClient(app) as tc:
            csrf = tc.post(
                "/api/auth/login",
                json={"username": "kayjaycee", "password": "VaultPass123!"},
            ).json()["csrf_token"]
            hdr = {"X-CSRF-Token": csrf}
            c1 = tc.post("/api/collections", json={"name": "ComfyUI 레퍼런스", "description": "크롭 소스 모음"}, headers=hdr).json()
            for mid in ingested[:3]:
                tc.post(f"/api/collections/{c1['id']}/items", json={"media_id": mid}, headers=hdr)
            tc.patch(f"/api/media/{ingested[0]}", json={"favorite": True, "tags": ["홈서버", "4K"]}, headers=hdr)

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

        try:
            with sync_playwright() as p:
                chrome_bin = Path("/usr/bin/google-chrome")
                launch_kw = {"headless": True, "args": ["--no-sandbox", "--disable-dev-shm-usage"], **({"executable_path": str(chrome_bin)} if chrome_bin.exists() else {})}
                browser = p.chromium.launch(**launch_kw)
                ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                page = ctx.new_page()

                page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                page.on("pageerror", lambda e: page_errors.append(str(e)))
                page.on(
                    "request",
                    lambda r: external_reqs.append(r.url)
                    if not (r.url.startswith(base_url) or r.url.startswith("data:") or r.url.startswith("blob:"))
                    else None,
                )
                page.on(
                    "response",
                    lambda r: range_206_hits.append(r.url)
                    if "/stream" in r.url and r.status == 206
                    else None,
                )

                # 1. Login gate
                page.goto(base_url, wait_until="networkidle")
                check("login gate visible before auth", page.locator("#loginGate").is_visible())
                check("encryption queue UI removed", page.locator("[data-view='ingest']").count() == 0)

                page.fill("#loginUsername", "kayjaycee")
                page.fill("#loginPassword", "VaultPass123!")
                page.click("#loginSubmit")
                page.wait_for_selector("#appShell:not([hidden])")
                page.wait_for_selector("#grid .card")
                check("library rendered 6 cards", page.locator("#grid .card").count() == 6)

                # 2. Multi-select mode & ZIP action bar screenshot
                page.click("#selectModeBtn")
                page.locator("#grid .card").nth(0).click()
                page.locator("#grid .card").nth(1).click()
                page.wait_for_selector("#selectBar:not([hidden])")
                check("multi-select bar shows 2 selected", "2개 선택" in page.locator("#selectCount").inner_text())
                page.screenshot(path=str(SHOTS_DIR / "v020-01-library-multiselect.png"))
                page.click("#selectCancelBtn")

                # 3. Direct upload via #uploadInput -> Floating Tray!
                page.set_input_files("#uploadInput", str(upload_file))
                page.wait_for_selector("#jobsTray:not([hidden])")
                page.wait_for_function("() => document.querySelectorAll('#grid .card').length === 7", timeout=15000)
                check("direct upload added 7th card and showed tray", page.locator("#grid .card").count() == 7)

                # 4. Open Player -> Edit Mode -> Live Video + Crop Overlay + Trim Timeline screenshot
                page.locator("#grid .card .poster").first.click()
                page.wait_for_selector("#playerOverlay:not([hidden])")
                page.wait_for_function("() => document.getElementById('videoEl').readyState >= 2", timeout=10000)
                page.click("#playerEditBtn")
                page.wait_for_selector("#editDock:not([hidden])")
                page.click("#editCropToggle")
                page.wait_for_selector("#cropOverlay:not([hidden])")
                page.click("#cropPresets [data-aspect='1:1']")
                page.wait_for_timeout(250)
                check("crop badge shows WxH · 1:1", "1:1" in page.locator("#cropBadge").inner_text())
                check("video remains playable while cropping", page.evaluate("() => !document.getElementById('videoEl').error"))
                page.screenshot(path=str(SHOTS_DIR / "v020-02-editor-crop-live.png"))

                # 5. Click Save -> IMMEDIATELY returns to main library + tracks edit job in floating tray!
                page.click("#editSubmitBtn")
                page.wait_for_selector("#playerOverlay", state="hidden", timeout=5000)
                check("save edit immediately closed player and returned to library", page.locator("#playerOverlay").is_hidden())
                page.wait_for_selector("#jobsTray:not([hidden])")
                page.wait_for_function(
                    "() => Array.from(document.querySelectorAll('.tray-item')).some(el => el.classList.contains('status-done') && el.textContent.includes('편집'))",
                    timeout=25000,
                )
                page.screenshot(path=str(SHOTS_DIR / "v020-03-library-jobs-tray.png"))

                # 6. Edited Videos View (with 5 sort pills + source badge + ZIP button)
                page.click("[data-view='edited']")
                page.wait_for_selector("#view-edited:not([hidden])")
                page.wait_for_selector("#editedGrid .card")
                check("edited view shows edited copy", page.locator("#editedGrid .card").count() >= 1)
                page.screenshot(path=str(SHOTS_DIR / "v020-04-edited-browse.png"))

                # 7. Player Encrypted Comments + Encrypted Frame Extraction / Contact Sheet drawer
                page.locator("#editedGrid .card .poster").first.click()
                page.wait_for_selector("#playerOverlay:not([hidden])")
                page.click("#playerExtrasBtn")
                page.wait_for_selector("#extrasDrawer:not([hidden])")
                page.fill("#commentInput", "1:1 크롭 결과 깔끔함 — ComfyUI 테스트용")
                page.click("#commentForm button[type='submit']")
                page.wait_for_selector("#commentsList .comment-item")
                check("encrypted comment added optimistically", page.locator("#commentsList .comment-item").count() == 1)
                page.click("[data-extras-tab='frames']")
                page.click("#contactSheetBtn")
                page.wait_for_selector("#framesList .frame-card img", timeout=20000)
                check("encrypted contact sheet rendered in drawer", page.locator("#framesList .frame-card").count() == 1)
                page.screenshot(path=str(SHOTS_DIR / "v020-05-player-extras-sheet.png"))
                page.click("#playerClose")

                # 8. Soft-delete -> Trash View
                page.click("[data-view='library']")
                page.wait_for_selector("#grid .card")
                page.locator("#grid .card").first.hover()
                page.locator("#grid .card [aria-label='휴지통으로 이동']").first.click()
                page.wait_for_timeout(300)
                page.click("[data-view='trash']")
                page.wait_for_selector("#trashGrid .card")
                check("trash view shows soft-deleted item", page.locator("#trashGrid .card").count() == 1)
                page.screenshot(path=str(SHOTS_DIR / "v020-06-trash-view.png"))

                check("Range 206 streaming exercised", len(range_206_hits) >= 1, len(range_206_hits))
                check("zero console errors", len(console_errors) == 0, console_errors)
                check("zero page errors", len(page_errors) == 0, page_errors)
                check("zero external network requests", len(external_reqs) == 0, external_reqs)

                browser.close()
        finally:
            server.should_exit = True
            srv_thread.join(timeout=5)

    failed = [c for c in checks if not c[1]]
    print(f"\nSummary: {len(checks) - len(failed)}/{len(checks)} checks passed.")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())

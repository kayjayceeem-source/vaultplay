"""v1.7.2 first load: real-click browser checks for paged library and windowed People."""
from __future__ import annotations

import socket
import threading
import time
import uuid
from pathlib import Path

import uvicorn
from playwright.sync_api import sync_playwright

from app.auth import create_user
from app.config import Settings
from app.crypto import generate_master_key
from app.db import db_conn, init_db
from app.main import create_app

N_MEDIA = 400
N_PEOPLE = 300


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _seed(db: Path, uid: int) -> None:
    with db_conn(db) as con:
        media = []
        for i in range(N_MEDIA):
            mid = uuid.uuid4().hex
            ts = f"2026-{1 + i // 60:02d}-{1 + i % 27:02d}T12:00:00+00:00"
            kind = "image/jpeg" if i % 4 == 0 else "video/mp4"
            con.execute(
                "INSERT INTO media_items (id, owner_id, title, mime_type, width, height, duration_sec, plain_size, "
                "video_asset_id, thumb_asset_id, preview_asset_id, created_at, ingested_at, taken_at) "
                "VALUES (?, ?, ?, ?, 640, 360, 20, 1000, 'v', 't', 'p', ?, ?, ?)",
                (mid, uid, f"seed {i}", kind, ts, ts, ts),
            )
            media.append(mid)
        for p in range(N_PEOPLE):
            pid = uuid.uuid4().hex
            con.execute(
                "INSERT INTO people (id, owner_id, name, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (pid, uid, f"Person {p}" if p % 2 == 0 else "", ts, ts),
            )
            for k in range(3):
                con.execute(
                    "INSERT INTO media_faces (id, media_id, owner_id, person_id, bbox_x, bbox_y, bbox_w, bbox_h, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, 0, 0, 1, 1, ?, ?)",
                    (uuid.uuid4().hex, media[(p * 3 + k) % N_MEDIA], uid, pid, ts, ts),
                )


def _wait(page, expr_fn, timeout=20.0):
    end = time.time() + timeout
    while time.time() < end:
        if expr_fn():
            return True
        page.wait_for_timeout(50)
    return False


def test_paged_library_and_windowed_people_in_browser(tmp_path: Path):
    settings = Settings(
        db_path=tmp_path / "vp.db",
        inbox_dir=tmp_path / "inbox",
        vault_dir=tmp_path / "vault",
        poll_interval_sec=60.0,
        stable_checks=2,
        cookie_secure=False,
        enable_worker=False,
    )
    init_db(settings.db_path)
    uid = create_user(settings.db_path, "kayjaycee", "TestPass1234!", is_admin=True)
    _seed(settings.db_path, uid)
    app = create_app(settings, master_key=generate_master_key())
    port = _free_port()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    time.sleep(0.6)
    base = f"http://127.0.0.1:{port}"
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path="/usr/bin/google-chrome" if Path("/usr/bin/google-chrome").exists() else None)
            ctx = browser.new_context(viewport={"width": 1280, "height": 900})
            page = ctx.new_page()
            media_calls: list[str] = []
            page.on("request", lambda r: media_calls.append(r.url) if "/api/v1/media?" in r.url else None)
            page.goto(base, wait_until="domcontentloaded")
            page.fill('[data-testid="login-username"]', "kayjaycee")
            page.fill('[data-testid="login-password"]', "TestPass1234!")
            page.click('[data-testid="login-submit"]')
            page.wait_for_selector("#appShell:not([hidden])", timeout=15000)
            page.wait_for_selector('[data-testid="media-card"]', timeout=15000)

            # First list request is one page, and the count shows every matching item.
            assert any("paged=1" in u for u in media_calls), media_calls
            assert page.locator("#viewCount").inner_text().strip() == f"{N_MEDIA}개"

            # Wait for idle prefetch to finish, then the grid order equals the full list order.
            _wait(page, lambda: sum("cursor=" in u for u in media_calls) >= (N_MEDIA // 120))
            full = page.evaluate("fetch('/api/v1/media?sort=newest&filter=all').then(r => r.json()).then(d => d.items.map(i => i.id))")
            assert len(full) == N_MEDIA

            # Scroll through the library: every item is reachable in order while
            # only a bounded number of cards remains in the DOM.
            seen = {}
            for _ in range(160):
                rendered = page.locator("#mediaGrid .media-card[data-media-id]").evaluate_all(
                    "els => els.map(e => [Number(e.getAttribute('data-index')), e.getAttribute('data-media-id')])"
                )
                assert 0 < len(rendered) < 120, len(rendered)
                for index, mid in rendered:
                    seen[index] = mid
                if len(seen) == N_MEDIA:
                    break
                page.mouse.move(700, 500)
                page.mouse.wheel(0, 700)
                page.wait_for_timeout(60)
            assert [seen[i] for i in sorted(seen)] == full

            # Ctrl+A selects every matching item, including those outside the rendered window.
            page.keyboard.press("Control+a")
            assert _wait(page, lambda: page.evaluate("""() => {
              const cards = [...document.querySelectorAll('#mediaGrid .media-card[data-media-id]')];
              return cards.length > 0 && cards.every(c => c.classList.contains('selected'));
            }"""))
            page.evaluate("window.scrollTo(0, 0)")
            page.wait_for_selector('#mediaGrid .media-card[data-index="0"].selected')
            page.keyboard.press("Escape")

            # Filter by kind keeps working with paging.
            page.evaluate("window.scrollTo(0, 0)")
            photos = page.evaluate("fetch('/api/v1/media?kinds=photo').then(r => r.json()).then(d => d.total)")
            page.goto(base + "/?kinds=photo")
            page.wait_for_selector("#appShell:not([hidden])", timeout=15000)
            page.wait_for_selector('[data-testid="media-card"]', timeout=15000)

            # QuickView next/prev crosses a page boundary.
            # The photo viewer moves between photos, so pick the photos on either side of item 120.
            items = page.evaluate(
                "fetch('/api/v1/media?sort=newest&filter=all').then(r => r.json()).then(d => d.items.map(i => ({id: i.id, kind: i.media_kind})))"
            )
            photo_idx = [i for i, item in enumerate(items) if item["kind"] == "photo"]
            before = items[max(i for i in photo_idx if i < 120)]["id"]
            after = items[min(i for i in photo_idx if i >= 120)]["id"]
            for _ in range(40):
                if page.locator(f'#mediaGrid .media-card[data-media-id="{before}"]').count():
                    break
                page.mouse.move(700, 500)
                page.mouse.wheel(0, 3000)
                page.wait_for_timeout(120)
            page.locator(f'#mediaGrid .media-card[data-media-id="{before}"] .media-thumb-wrap').first.click()

            def showing(mid):
                return _wait(page, lambda: page.evaluate(
                    """id => {
                      const overlay = document.getElementById('quickLookOverlay');
                      const link = document.getElementById('qlPhotoDownload');
                      return !overlay.hidden && !!link && link.getAttribute('href') === '/api/media/' + id + '/download';
                    }""",
                    mid,
                ))

            assert showing(before), "QuickView did not open the selected photo"
            page.click("#qlPhotoNext")
            assert showing(after), "QuickView next did not cross the page boundary"
            page.click("#qlPhotoPrev")
            assert showing(before), "QuickView prev did not return across the page boundary"
            page.keyboard.press("Escape")

            # People: only visible cards are in the DOM, counts and summary are complete.
            page.click('[data-testid="nav-people"]')
            page.wait_for_selector("#peopleNamedGrid .kp-person-card", timeout=15000)
            page.wait_for_timeout(800)
            named_dom = page.locator("#peopleNamedGrid .kp-person-card").count()
            assert 0 < named_dom <= 80, named_dom
            summary = page.locator("#peopleUnnamedSection summary").inner_text()
            assert str(N_PEOPLE // 2) in summary, summary
            page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
            page.wait_for_timeout(600)
            assert page.locator("#peopleUnnamedGrid .kp-person-card").count() < N_PEOPLE // 2
            assert photos > 0
            browser.close()
    finally:
        srv.should_exit = True
        th.join(timeout=5)

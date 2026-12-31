"""v1.7.2 first load: clicking a filter shows every matching paged item and the right count."""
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


def test_clicking_kind_filter_with_paged_library(tmp_path: Path):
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

            expected = page.evaluate("fetch('/api/v1/media?kinds=photo').then(r => r.json()).then(d => d.items.map(i => i.id))")
            assert len(expected) == N_MEDIA // 4
            media_calls.clear()
            page.locator('[data-testid="filter-trigger"]').click()
            page.locator("#filterPopover").wait_for(state="visible", timeout=5000)
            page.locator('[data-testid="filter-pill-kinds-photo"]').click()
            assert _wait(page, lambda: page.locator("#viewCount").inner_text().strip() == f"{len(expected)}개")
            assert any("paged=1" in u and "kinds=photo" in u for u in media_calls), media_calls
            page.keyboard.press("Escape")
            seen = {}
            for _ in range(100):
                shown = page.locator("#mediaGrid .media-card").evaluate_all(
                    "els => els.map(e => [Number(e.getAttribute('data-index')), e.getAttribute('data-media-id')])"
                )
                assert len(shown) < 120, len(shown)
                seen.update(shown)
                actual = [seen[i] for i in sorted(seen)]
                if actual == expected:
                    break
                page.mouse.move(700, 500)
                page.mouse.wheel(0, 700)
                page.wait_for_timeout(60)
            assert [seen[i] for i in sorted(seen)] == expected
            browser.close()
    finally:
        srv.should_exit = True
        th.join(timeout=5)

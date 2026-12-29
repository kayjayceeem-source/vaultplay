"""Playwright E2E test for v1.6.0 Grid Justified/Row-Fill (F097/F098) & Local Date Grouping (F069)."""
from __future__ import annotations

import socket
import threading
import time
from pathlib import Path

import uvicorn
from playwright.sync_api import sync_playwright

from app.auth import create_user
from app.config import Settings
from app.crypto import generate_master_key
from app.db import db_conn, init_db
from app.main import create_app


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_grid_justified_layout_no_stretch_and_local_date_grouping(tmp_path: Path):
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
    app = create_app(settings, master_key=generate_master_key())

    # Seed 5 date groups covering:
    # 1) 2026-12-28 (ET night: 2026-12-29T04:15:00Z -> must group as 2026-12-28, NOT 2026-12-29!): 1 portrait item
    # 2) 2026-12-27: 2 items (1 portrait, 1 landscape)
    # 3) 2026-12-26: 3 portrait-only items
    # 4) 2026-12-25: 3 landscape-only items
    # 5) 2026-12-24: 4 mixed items
    rows = [
        ("m_1_solo", "Solo Portrait ET Night", 1080, 1920, "2026-12-29T04:15:00Z"),
        ("m_2_a", "Two Group Portrait", 1080, 1920, "2026-12-27T15:00:00Z"),
        ("m_2_b", "Two Group Landscape", 1920, 1080, "2026-12-27T14:00:00Z"),
        ("m_3_p1", "Portrait Only 1", 1080, 1920, "2026-12-26T15:00:00Z"),
        ("m_3_p2", "Portrait Only 2", 1080, 1920, "2026-12-26T14:00:00Z"),
        ("m_3_p3", "Portrait Only 3", 1080, 1920, "2026-12-26T13:00:00Z"),
        ("m_4_l1", "Landscape Only 1", 1920, 1080, "2026-12-25T15:00:00Z"),
        ("m_4_l2", "Landscape Only 2", 1920, 1080, "2026-12-25T14:00:00Z"),
        ("m_4_l3", "Landscape Only 3", 1920, 1080, "2026-12-25T13:00:00Z"),
        ("m_5_m1", "Mixed 1 Portrait", 1080, 1920, "2026-12-24T15:00:00Z"),
        ("m_5_m2", "Mixed 2 Landscape", 1920, 1080, "2026-12-24T14:00:00Z"),
        ("m_5_m3", "Mixed 3 Portrait", 1080, 1920, "2026-12-24T13:00:00Z"),
        ("m_5_m4", "Mixed 4 Landscape", 1920, 1080, "2026-12-24T12:00:00Z"),
    ]
    with db_conn(settings.db_path) as con:
        for mid, title, w, h, ts in rows:
            con.execute(
                "INSERT INTO media_items (id, owner_id, title, source_name, mime_type, width, height, duration_sec, plain_size, video_asset_id, thumb_asset_id, preview_asset_id, created_at, ingested_at) "
                "VALUES (?, ?, ?, 'v.mp4', 'video/mp4', ?, ?, 15.0, 1000, ?, ?, ?, ?, ?)",
                (mid, uid, title, w, h, f"v_{mid}", f"t_{mid}", f"p_{mid}", ts, ts),
            )

    port = _free_port()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    time.sleep(0.5)
    base = f"http://127.0.0.1:{port}"

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path="/usr/bin/google-chrome" if Path("/usr/bin/google-chrome").exists() else None)
            ctx = browser.new_context(viewport={"width": 1280, "height": 900}, timezone_id="America/New_York")
            page = ctx.new_page()
            page.goto(base, wait_until="domcontentloaded")
            page.fill('[data-testid="login-username"]', "kayjaycee")
            page.fill('[data-testid="login-password"]', "TestPass1234!")
            page.click('[data-testid="login-submit"]')
            page.wait_for_selector("#appShell:not([hidden])", timeout=15000)
            page.wait_for_selector('[data-testid="media-card"]', timeout=15000)
            page.wait_for_timeout(400)

            # 1. Verify F069: 2026-12-29T04:15:00Z grouped as 2026-12-28 (ET), NOT 2026-12-29!
            headers = page.locator(".media-date-header").evaluate_all(
                "els => els.map(e => ({key: e.getAttribute('data-date-key'), text: e.innerText}))"
            )
            keys = [h["key"] for h in headers]
            assert "2026-12-28" in keys, f"Expected local ET date 2026-12-28 in headers, got {headers}"
            assert "2026-12-29" not in keys, f"UTC leak: 2026-12-29 should not appear in ET timezone: {headers}"

            # 2. Verify F097/F098: 1-item portrait card is NOT stretched to full container width (~1000px)
            grid_box = page.locator("#mediaGrid").bounding_box()
            solo_box = page.locator('[data-media-id="m_1_solo"]').bounding_box()
            assert grid_box and solo_box
            assert solo_box["width"] < grid_box["width"] * 0.45, (
                f"1-item portrait card stretched too wide! card={solo_box['width']:.1f}px vs grid={grid_box['width']:.1f}px"
            )
            # Portrait card should be left-aligned
            assert solo_box["x"] - grid_box["x"] < 12, f"Solo card not left-aligned: dx={solo_box['x'] - grid_box['x']}"

            # 3. Verify 2-item group & portrait-only cards are NOT stretched into horizontal strips
            for mid in ("m_2_a", "m_3_p1", "m_3_p2", "m_3_p3"):
                b = page.locator(f'[data-media-id="{mid}"]').bounding_box()
                assert b and b["width"] < grid_box["width"] * 0.45, f"Portrait card {mid} stretched: {b}"

            # Save screenshot for visual confirmation
            out_dir = Path("/workspace/vaultplay-v160/tests/live_check")
            out_dir.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(out_dir / "grid_layout_verify.png"), full_page=True)
            browser.close()
    finally:
        srv.should_exit = True
        th.join(timeout=5)

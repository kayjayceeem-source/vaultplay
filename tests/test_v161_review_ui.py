"""v1.6.1 review follow-up: browser click paths for the new compression UI entry points.

- M5: bulk bar '용량 줄이기' (#bulkCompressBtn) must open the compress modal for the selected cards,
  and the library must refresh after the batch finishes (new copy card appears without reload).
- L4: logging out closes #compressModal so the next session does not see the previous user's modal.
- L1: overwrite mode and the bloated-edits banner ask for confirmation and send X-Confirm-Destructive.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from test_v161_d_behavior_extra import _Server, _launch, _login_upload, _api_json, _make_normal_video
from test_v161_d_features import _make_high_bitrate_video


def _select_card(page, media_id: str) -> None:
    card = page.locator(f'[data-testid="media-card"][data-media-id="{media_id}"]').first
    card.hover()
    card.locator('[data-testid="card-select"]').click()


def _wait_estimate(page) -> None:
    page.wait_for_function(
        "() => !document.getElementById('compressEstimateSummary').textContent.includes('계산 중')", timeout=15000
    )


def test_m5_bulk_compress_button_opens_modal_and_refreshes_library(tmp_path: Path):
    from playwright.sync_api import sync_playwright

    a = tmp_path / "bulk_a.mp4"
    b = tmp_path / "bulk_b.mp4"
    _make_high_bitrate_video(a, dur=3.0)
    _make_high_bitrate_video(b, dur=3.5)
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        csrf, (aid, bid) = _login_upload(page, srv.base, [(a, "video/mp4"), (b, "video/mp4")])
        page.goto(srv.base, wait_until="networkidle")
        page.locator('[data-testid="media-card"]').first.wait_for(state="visible", timeout=8000)
        before_cards = page.locator('[data-testid="media-card"]').count()
        _select_card(page, aid)
        _select_card(page, bid)
        btn = page.locator("#bulkCompressBtn")
        btn.wait_for(state="visible", timeout=5000)
        btn.click()
        modal = page.locator("#compressModal")
        modal.wait_for(state="visible", timeout=5000)
        _wait_estimate(page)
        assert "대상 2개" in page.locator("#compressEstimateSummary").inner_text()

        list_requests: list[str] = []
        page.on("request", lambda r: list_requests.append(r.url) if "/api/v1/media" in r.url.split("?")[0][-13:] else None)
        with page.expect_response(lambda r: r.url.endswith("/api/media/compress/batch")) as resp:
            page.locator('[data-testid="compress-run-btn"]').click()
        body = resp.value.json()
        assert body["compressed"] == 2, body
        modal.wait_for(state="hidden", timeout=5000)
        page.wait_for_function(
            f"() => document.querySelectorAll('[data-testid=\"media-card\"]').length === {before_cards + 2}",
            timeout=8000,
        )
        assert list_requests, "library list was not re-fetched after batch compression"
        items = _api_json(page, srv.base, "/api/media")["items"]
        assert len(items) == before_cards + 2
        assert errors == [], errors
        browser.close()


def test_l4_logout_closes_compress_modal(tmp_path: Path):
    from playwright.sync_api import sync_playwright

    a = tmp_path / "logout_a.mp4"
    _make_high_bitrate_video(a, dur=3.0)
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        _login_upload(page, srv.base, [(a, "video/mp4")])
        page.goto(srv.base, wait_until="networkidle")
        page.locator('[data-testid="media-card"]').first.wait_for(state="visible", timeout=8000)
        # Open the modal through the viewer button, which works independently of the bulk button.
        page.locator('[data-testid="media-card"]').first.click()
        page.locator('[data-testid="ql-compress-btn"]').wait_for(state="visible", timeout=8000)
        page.locator('[data-testid="ql-compress-btn"]').click()
        page.locator("#compressModal").wait_for(state="visible", timeout=5000)
        page.evaluate("() => document.getElementById('logoutBtn').click()")
        page.locator("#loginView").wait_for(state="visible", timeout=8000)
        assert page.evaluate("() => document.getElementById('compressModal').hidden") is True, "compress modal stayed open after logout"
        browser.close()


def test_l1_ui_overwrite_and_bloated_banner_confirm_then_send_header(tmp_path: Path):
    from playwright.sync_api import sync_playwright
    from app.db import db_write_conn

    big = tmp_path / "ow_big.mp4"
    parent = tmp_path / "parent_small.mp4"
    bloated = tmp_path / "bloated_edit.mp4"
    _make_high_bitrate_video(big, dur=3.0)
    _make_normal_video(parent, dur=3.0)
    _make_high_bitrate_video(bloated, dur=3.5)  # distinct bytes, otherwise upload dedupes into big
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        csrf, (big_id, pid, eid) = _login_upload(
            page, srv.base, [(big, "video/mp4"), (parent, "video/mp4"), (bloated, "video/mp4")]
        )
        with db_write_conn(srv.app.state.settings.db_path) as conn:
            conn.execute("UPDATE media_items SET parent_media_id = ? WHERE id = ?", (pid, eid))
        sent: list[tuple[str, str | None]] = []
        page.on(
            "request",
            lambda r: sent.append((r.url, r.headers.get("x-confirm-destructive")))
            if r.method == "POST" and ("/compress" in r.url)
            else None,
        )

        # Overwrite from the viewer: cancel first, then confirm.
        page.goto(srv.base, wait_until="networkidle")
        page.locator(f'[data-testid="media-card"][data-media-id="{big_id}"]').first.click()
        page.locator('[data-testid="ql-compress-btn"]').wait_for(state="visible", timeout=8000)
        page.locator('[data-testid="ql-compress-btn"]').click()
        page.locator("#compressModal").wait_for(state="visible", timeout=5000)
        _wait_estimate(page)
        page.locator("#compressModeOverwrite").check()
        page.locator('[data-testid="compress-run-btn"]').click()
        cancel = page.locator('[data-testid="confirm-cancel"]')
        cancel.wait_for(state="visible", timeout=5000)
        cancel.click()
        page.wait_for_timeout(500)
        assert not [s for s in sent if s[0].endswith("/compress/batch")], "cancel must not send the batch request"
        page.locator('[data-testid="compress-run-btn"]').click()
        ok = page.locator('[data-testid="confirm-ok"]')
        ok.wait_for(state="visible", timeout=5000)
        with page.expect_response(lambda r: r.url.endswith("/api/media/compress/batch")) as resp:
            ok.click()
        assert resp.value.json()["compressed"] == 1
        batch = [s for s in sent if s[0].endswith("/compress/batch")]
        assert batch and batch[-1][1], f"overwrite batch request lacked X-Confirm-Destructive: {batch}"
        page.locator("#compressModal").wait_for(state="hidden", timeout=5000)

        # Bloated edits banner: confirm, then the request carries the header.
        if page.locator('[data-testid="ql-close"]').is_visible():
            page.locator('[data-testid="ql-close"]').click()
        page.goto(srv.base, wait_until="networkidle")
        banner = page.locator('[data-testid="bloated-edits-banner"]')
        banner.wait_for(state="visible", timeout=8000)
        page.locator('[data-testid="bloated-edits-compress-btn"]').click()
        ok = page.locator('[data-testid="confirm-ok"]')
        ok.wait_for(state="visible", timeout=5000)
        with page.expect_response(lambda r: r.url.endswith("/api/media/bloated-edits/compress")) as resp:
            ok.click()
        assert resp.value.json()["replaced"] == 1
        blo = [s for s in sent if s[0].endswith("/bloated-edits/compress")]
        assert blo and blo[-1][1], f"bloated compress request lacked X-Confirm-Destructive: {blo}"
        assert errors == [], errors
        browser.close()

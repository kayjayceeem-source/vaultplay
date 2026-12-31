"""v1.7.2: compression toasts report only what the server actually compressed."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.db import db_write_conn
from test_v161_d_features import _make_high_bitrate_video, _make_tiny_compressed_video
from test_v161_d_behavior_extra import _Server, _launch, _login_upload, _api_json
from test_v161_review_ui import _select_card, _wait_estimate


def _record_toasts(page) -> None:
    page.evaluate("""() => {
        window.__seenToasts = [];
        const stack = document.getElementById('toastStack');
        new MutationObserver((mutations) => {
            for (const m of mutations) {
                for (const el of m.addedNodes) {
                    if (el.nodeType === 1 && el.classList.contains('toast')) {
                        window.__seenToasts.push({text: el.textContent, error: el.classList.contains('error')});
                    }
                }
            }
        }).observe(stack, {childList: true});
    }""")


def _wait_toast(page, text: str) -> list[dict]:
    page.wait_for_function(
        "(text) => window.__seenToasts.some(t => t.text.includes(text))", arg=text, timeout=30000
    )
    return page.evaluate("() => window.__seenToasts")


def _click_compress(page, entry: str, edits: list[str]) -> None:
    if entry == "banner":
        page.locator('[data-testid="bloated-edits-compress-btn"]').click()
        page.locator('[data-testid="confirm-ok"]').click()
        return
    if entry == "single":
        page.locator(f'[data-testid="media-card"][data-media-id="{edits[0]}"]').first.click()
        page.locator('[data-testid="ql-compress-btn"]').click()
    else:
        for eid in edits:
            _select_card(page, eid)
        page.locator("#bulkCompressBtn").click()
    page.locator('[data-testid="compress-modal"]').wait_for(state="visible", timeout=5000)
    _wait_estimate(page)
    page.wait_for_function("() => !document.getElementById('compressRunBtn').disabled", timeout=15000)
    page.locator('[data-testid="compress-run-btn"]').click()


@pytest.fixture()
def videos(tmp_path: Path):
    parent = tmp_path / "parent_tiny.mp4"
    first = tmp_path / "edit_one.mp4"
    second = tmp_path / "edit_two.mp4"
    _make_tiny_compressed_video(parent, dur=3.0)
    _make_high_bitrate_video(first, dur=3.0)
    _make_high_bitrate_video(second, dur=3.5)
    return [parent, first, second]


def _setup(page, srv, videos, entry):
    if entry == "single":
        videos = videos[:2]
    _, ids = _login_upload(page, srv.base, [(v, "video/mp4") for v in videos])
    pid, edits = ids[0], ids[1:]
    with db_write_conn(srv.app.state.settings.db_path) as conn:
        for eid in edits:
            conn.execute("UPDATE media_items SET parent_media_id = ? WHERE id = ?", (pid, eid))
    page.goto(srv.base, wait_until="networkidle")
    page.locator('[data-testid="bloated-edits-banner"]').wait_for(state="visible", timeout=8000)
    _record_toasts(page)
    return edits


@pytest.mark.parametrize(
    "entry,failure",
    [
        ("banner", "http500"),
        ("banner", "network"),
        ("banner", "item-failures"),
        ("single", "http500"),
        ("bulk", "network"),
        ("bulk", "item-failures"),
    ],
)
def test_failed_compress_request_shows_error_and_keeps_items(tmp_path: Path, videos, entry: str, failure: str):
    from playwright.sync_api import sync_playwright

    endpoint = "/api/media/bloated-edits/compress" if entry == "banner" else "/api/media/compress/batch"
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        edits = _setup(page, srv, videos, entry)

        def inject(route):
            if failure == "network":
                route.abort("failed")
            elif failure == "http500":
                # Even a body that looks successful must not win over an HTTP error.
                route.fulfill(status=500, content_type="application/json", body=json.dumps({
                    "ok": True, "replaced": len(edits), "compressed": len(edits), "failed": 0, "skipped": 0,
                }))
            else:
                route.fulfill(status=200, content_type="application/json", body=json.dumps({
                    "ok": True, "replaced": 0, "compressed": 0, "failed": len(edits), "skipped": 0,
                    "total_savings_bytes": 0,
                    "results": [{"ok": False, "media_id": eid, "error": "synthetic failure"} for eid in edits],
                }))

        page.route("**" + endpoint, inject)
        _click_compress(page, entry, edits)
        subject = "부푼 편집본" if entry == "banner" else "영상"
        expected = f"{subject} {len(edits)}개를 압축하지 못했습니다."
        toasts = _wait_toast(page, expected)
        assert any(t["error"] and expected in t["text"] for t in toasts), toasts
        assert not any("압축 완료" in t["text"] for t in toasts), toasts

        scan = _api_json(page, srv.base, "/api/media/bloated-edits")
        assert sorted(i["id"] for i in scan["items"]) == sorted(edits)
        banner = page.locator('[data-testid="bloated-edits-banner"]')
        banner.wait_for(state="visible", timeout=8000)

        page.unroute("**" + endpoint)
        with page.expect_response(lambda r: r.url.endswith("/api/media/bloated-edits"), timeout=8000):
            page.reload(wait_until="networkidle")
        banner.wait_for(state="visible", timeout=8000)
        assert f"편집본 {len(edits)}개" in page.locator("#bloatedEditsText").inner_text()

        # Retrying after the failure clears the items and shows a real success message.
        if entry == "banner" and failure == "http500":
            _record_toasts(page)
            _click_compress(page, "banner", edits)
            retry = _wait_toast(page, f"부푼 편집본 {len(edits)}개 압축 완료")
            assert not any(t["error"] for t in retry), retry
            banner.wait_for(state="hidden", timeout=8000)
        browser.close()


@pytest.mark.parametrize("entry", ["banner", "bulk"])
def test_partial_compress_failure_is_an_error_and_keeps_only_failed_item(tmp_path: Path, videos, entry: str, monkeypatch):
    from playwright.sync_api import sync_playwright
    from app import routes_compress

    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        edits = _setup(page, srv, videos, entry)
        failing = edits[1]
        original = routes_compress.compress_media_item

        def fail_one(settings, master_key, owner_id, media_id, **kwargs):
            if media_id == failing:
                return {"ok": False, "media_id": media_id, "error": "synthetic failure"}
            return original(settings, master_key, owner_id, media_id, **kwargs)

        monkeypatch.setattr(routes_compress, "compress_media_item", fail_one)
        _click_compress(page, entry, edits)
        subject = "부푼 편집본" if entry == "banner" else "영상"
        toasts = _wait_toast(page, f"{subject} 1개를 압축하지 못했습니다.")
        error = next(t for t in toasts if "압축하지 못했습니다" in t["text"])
        assert error["error"] and "압축 성공 1개" in error["text"], toasts
        assert not any("압축 완료" in t["text"] for t in toasts), toasts

        with page.expect_response(lambda r: r.url.endswith("/api/media/bloated-edits"), timeout=8000) as reloaded:
            page.reload(wait_until="networkidle")
        assert [i["id"] for i in _api_json(page, srv.base, "/api/media/bloated-edits")["items"]] == [failing]
        page.locator('[data-testid="bloated-edits-banner"]').wait_for(state="visible", timeout=8000)
        assert "편집본 1개" in page.locator("#bloatedEditsText").inner_text()
        browser.close()

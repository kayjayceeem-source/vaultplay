"""Logged-out page load must not request /api/media/bloated-edits (avoids a 401 console error)."""
from __future__ import annotations

from pathlib import Path

from playwright.sync_api import sync_playwright

from test_v161_d_behavior_extra import _Server, _launch


def test_logged_out_page_does_not_request_bloated_edits(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_context(viewport={"width": 1280, "height": 800}).new_page()
        bloated: list[int] = []
        unauthorized: list[str] = []
        console_401: list[str] = []

        def on_response(resp):
            if "/api/media/bloated-edits" in resp.url and resp.request.method == "GET":
                bloated.append(resp.status)
            if resp.status == 401:
                unauthorized.append(resp.request.method + " " + resp.url)

        def on_console(msg):
            text = msg.text or ""
            if msg.type == "error" and "401" in text:
                console_401.append(text)

        page.on("response", on_response)
        page.on("console", on_console)
        page.goto(srv.base)
        page.wait_for_selector("#loginUsername", state="visible", timeout=10000)
        # The old refresh ran 800ms after load; wait until that moment has passed.
        page.wait_for_timeout(1600)
        assert bloated == [], f"logged-out load requested bloated-edits: {bloated}"
        # /api/auth/me returns 401 for a logged-out visitor; that probe is expected.
        assert all(u.endswith("/api/auth/me") for u in unauthorized), unauthorized
        assert not any("bloated-edits" in u for u in unauthorized), unauthorized

        page.fill("#loginUsername", "tester")
        page.fill("#loginPassword", "Password123!")
        page.click('[data-testid="login-submit"]')
        page.wait_for_selector("#appShell", state="visible", timeout=10000)
        page.wait_for_function(
            "() => performance.getEntriesByType('resource').some(e => e.name.includes('/api/media/bloated-edits'))",
            timeout=8000,
        )
        assert bloated and all(s == 200 for s in bloated), bloated
        browser.close()

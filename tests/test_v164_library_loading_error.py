"""N2: a failed Library list request must clear the grid loading state."""
from __future__ import annotations

from pathlib import Path

from playwright.sync_api import sync_playwright

from test_v161_d_behavior_extra import _Server, _launch


def test_library_request_failure_clears_loading_state(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_context(viewport={"width": 1280, "height": 800}).new_page()
        page.goto(srv.base)
        page.fill("#loginUsername", "tester")
        page.fill("#loginPassword", "Password123!")
        page.click('[data-testid="login-submit"]')
        page.wait_for_selector("#appShell", state="visible", timeout=10000)
        page.wait_for_function(
            "() => !document.getElementById('mediaGrid').classList.contains('is-loading')",
            timeout=8000,
        )

        def fail_list(route):
            route.fulfill(status=500, content_type="application/json", body='{"detail":"mock failure"}')

        page.route("**/api/v1/media**", fail_list)
        page.fill("#searchInput", "n2-force-reload")
        page.keyboard.press("Enter")
        page.locator(".toast.error").first.wait_for(state="visible", timeout=8000)
        page.wait_for_timeout(300)
        state = page.evaluate(
            """() => {
              const g = document.getElementById('mediaGrid');
              return {loading: g.classList.contains('is-loading'), busy: g.getAttribute('aria-busy')};
            }"""
        )
        assert state == {"loading": False, "busy": None}, state
        browser.close()

"""Open every main screen by touch at 390x844 and check that the page does not scroll sideways."""
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from test_v173_layout_and_overlays_browser import CHROME_BIN, live_server, _login_page

SCREENS = [
    ("library", "#libraryView"),
    ("edited", "#libraryView"),
    ("collections", "#collectionsView"),
    ("people", "#peopleView"),
    ("downloads", "#downloadsView"),
    ("jobs", "#jobsView"),
    ("trash", "#trashView"),
    ("ai-settings", "#aiSettingsView"),
    ("admin", "#adminView"),
    ("studio", "#studioView"),
    ("shorts", "#shortsView"),
]


def test_mobile_every_navigation_screen(live_server):
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=CHROME_BIN if Path(CHROME_BIN).exists() else None)
        try:
            ctx = browser.new_context(
                viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True
            )
            page = ctx.new_page()
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("response", lambda r: errors.append(f"{r.status} {r.url}") if r.status >= 500 else None)
            _login_page(page, live_server["url"])

            for name, view in SCREENS:
                page.locator('[data-testid="mobile-nav-more"]').tap()
                page.wait_for_function(
                    "document.getElementById('appShell').classList.contains('mobile-sidebar-open')"
                )
                target = page.locator(f'#sidebar [data-testid="nav-{name}"]')
                expect(target).to_be_visible()
                target.tap()
                expect(page.locator(view)).to_be_visible()
                expect(target).to_have_attribute("aria-current", "page")
                page.wait_for_function(
                    "!document.getElementById('appShell').classList.contains('mobile-sidebar-open')"
                )
                overflow = page.evaluate(
                    "() => document.documentElement.scrollWidth - window.innerWidth"
                )
                assert overflow <= 0, f"{name}: horizontal overflow {overflow}px"

            assert errors == [], errors
        finally:
            browser.close()

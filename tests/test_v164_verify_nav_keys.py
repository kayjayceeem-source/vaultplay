"""v1.6.4 result verification: browser Back, Esc and outside-click behaviour.

Audit items: F015 F016 F017 F018 F019 F020 F022 F023 F024 F025 F026 F027 F028.
Outcomes are the visible app state after the key/navigation (which view is open,
which layer closed, whether edit state survived), not just that a handler ran.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from verify119_helpers import (
    _Server, _launch, _make_photo, login_ui, make_video, nav, uid, wait_until,
)

JS_VISIBLE = "sel => { const e = document.querySelector(sel); return !!e && !e.hidden && e.getClientRects().length > 0 && getComputedStyle(e).visibility !== 'hidden'; }"


def vis(page, sel: str) -> bool:
    return page.evaluate(JS_VISIBLE, sel)


def wait_vis(page, sel: str, timeout: int = 8000):
    page.wait_for_function(JS_VISIBLE, arg=sel, timeout=timeout)


def wait_hidden(page, sel: str, timeout: int = 8000):
    page.wait_for_function("sel => !(" + JS_VISIBLE + ")(sel)", arg=sel, timeout=timeout)


def active_view(page) -> str:
    return page.evaluate(
        """() => { const b = document.querySelector('.nav-item.active, .nav-item[aria-current="page"]');
                   return b ? (b.getAttribute('data-view') || '') : ''; }"""
    )


def open_card(page, mid: str):
    card = page.locator(f'#mediaGrid [data-media-id="{mid}"]').first
    card.wait_for(state="visible", timeout=10000)
    card.click()
    wait_vis(page, "#quickLookOverlay")


def upload_photo(api, tmp_path, name) -> str:
    p = tmp_path / f"{name}.png"
    _make_photo(p)
    return api.upload(p, "image/png")


def upload_video(api, tmp_path, name) -> str:
    p = tmp_path / f"{name}.mp4"
    make_video(p, dur=4.0)
    return api.upload(p, "video/mp4")


def go_back(page):
    page.go_back(wait_until="commit")


# ── Back button ──────────────────────────────────────────────────────────────

def test_f015_back_closes_only_quickview(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        mid = upload_photo(api, tmp_path, uid("f015"))
        page.reload()
        open_card(page, mid)
        go_back(page)
        wait_hidden(page, "#quickLookOverlay")
        assert vis(page, "#appShell"), "F015: back left the app"
        assert active_view(page) in ("library", ""), active_view(page)
        assert page.locator(f'#mediaGrid [data-media-id="{mid}"]').count() == 1
        browser.close()


def test_f016_back_from_person_detail_returns_to_people(tmp_path: Path) -> None:
    import numpy as np
    from test_v164_verify_confirm_undo import _seed_person
    from verify119_helpers import owner_id
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        mid = upload_photo(api, tmp_path, uid("f016"))
        pid, _ = _seed_person(srv, owner_id(srv), mid, uid("Person"))
        from test_v164_verify_people_search import ensure_visible
        ensure_visible(srv, owner_id(srv), mid, pid)
        nav(page, "nav-people")
        card = page.locator(f'.kp-person-card[data-person-id="{pid}"]')
        card.wait_for(state="visible", timeout=8000)
        card.click()
        wait_vis(page, '[data-testid="btn-persondetailback"]')
        go_back(page)
        wait_hidden(page, '[data-testid="btn-persondetailback"]')
        assert active_view(page) == "people", f"F016: back went to {active_view(page)}"
        card.wait_for(state="visible", timeout=5000)
        browser.close()


def test_f017_back_from_collection_detail_returns_to_collections(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        mid = upload_photo(api, tmp_path, uid("f017"))
        col = api.post("/api/collections", {"name": uid("col")})
        cid = col.get("id") or col["collection"]["id"]
        api.post(f"/api/collections/{cid}/items", {"media_id": mid})
        nav(page, "nav-collections")
        card = page.locator(f'.col-card[data-collection-id="{cid}"]')
        card.wait_for(state="visible", timeout=8000)
        card.click()
        wait_vis(page, '[data-testid="btn-collectionback"]')
        go_back(page)
        wait_hidden(page, '[data-testid="btn-collectionback"]')
        assert active_view(page) == "collections", f"F017: back went to {active_view(page)}"
        card.wait_for(state="visible", timeout=5000)
        browser.close()


def test_f018_back_closes_photo_edit_and_leaves_studio(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        mid = upload_photo(api, tmp_path, uid("f018"))
        page.reload()
        open_card(page, mid)
        page.locator('[data-testid="ql-photo-edit"]').click()
        wait_vis(page, "#qlPhotoEditDock")
        go_back(page)
        # Back must not leave the app; edit closes (to viewer or library).
        wait_until(page, lambda: not vis(page, "#qlPhotoEditDock"), what="F018: back closes photo edit")
        assert vis(page, "#appShell"), "F018: back left the app from photo edit"
        if vis(page, "#quickLookOverlay"):
            page.keyboard.press("Escape")
            wait_hidden(page, "#quickLookOverlay")

        nav(page, "nav-studio")
        wait_until(page, lambda: active_view(page) == "studio", what="studio view")
        go_back(page)
        wait_until(page, lambda: active_view(page) == "library", what="F018: back from studio returns to library")
        assert vis(page, "#appShell")
        browser.close()


def test_f019_back_from_trash_returns_to_previous_view(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        login_ui(page, srv.base)
        nav(page, "nav-trash")
        wait_until(page, lambda: active_view(page) == "trash", what="trash view")
        go_back(page)
        wait_until(page, lambda: active_view(page) == "library", what="F019: back from trash")
        assert vis(page, "#appShell"), "F019: back left the app"
        browser.close()


def test_f020_back_after_logout_does_not_show_previous_account(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        mid = upload_photo(api, tmp_path, uid("f020"))
        nav(page, "nav-trash")
        nav(page, "nav-library")
        page.locator('[data-testid="btn-logout"]').click()
        wait_vis(page, "#loginUsername")
        go_back(page)
        page.wait_for_function("() => true")
        wait_until(page, lambda: vis(page, "#loginUsername") or vis(page, "#appShell"), what="page settled after back")
        assert not vis(page, "#appShell"), "F020: back after logout re-opened the app shell"
        assert page.locator(f'[data-media-id="{mid}"]:visible').count() == 0, "F020: previous account media visible"
        me = page.request.get(srv.base + "/api/auth/me")
        assert me.status == 401, f"F020: session still valid after logout: {me.status}"
        browser.close()


# ── Esc ──────────────────────────────────────────────────────────────────────

def test_f022_escape_in_video_edit_returns_to_player(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        mid = upload_video(api, tmp_path, uid("f022"))
        page.reload()
        open_card(page, mid)
        page.locator('[data-testid="ql-video-edit"]').click()
        wait_vis(page, "#qlEditDock")
        page.keyboard.press("Escape")
        wait_hidden(page, "#qlEditDock")
        assert vis(page, "#quickLookOverlay"), "F022: Esc closed the player instead of returning to it"
        browser.close()


def test_f023_escape_closes_only_color_popover(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        mid = upload_photo(api, tmp_path, uid("f023"))
        page.reload()
        open_card(page, mid)
        page.locator('[data-testid="ql-photo-edit"]').click()
        wait_vis(page, "#qlPhotoEditDock")
        page.locator('[data-testid="btn-phototoolcolor"]').click()
        page.wait_for_function(
            "() => Array.from(document.querySelectorAll('#photoColorPopup')).some(e => !e.hidden && e.getClientRects().length)",
            timeout=5000,
        )
        page.keyboard.press("Escape")
        page.wait_for_function(
            "() => !Array.from(document.querySelectorAll('#photoColorPopup')).some(e => !e.hidden && e.getClientRects().length)",
            timeout=5000,
        )
        assert vis(page, "#qlPhotoEditDock"), "F023: Esc closed the editor instead of only the popover"
        assert vis(page, "#quickLookOverlay")
        browser.close()


def test_f024_escape_clears_selection(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        ids = []
        for i, pat in enumerate(["testsrc2", "smptebars", "rgbtestsrc"]):
            ph = tmp_path / f"{uid('f024')}.png"
            _make_photo(ph, pattern=pat)
            ids.append(api.upload(ph, "image/png"))
        assert len(set(ids)) == 3
        page.reload()
        for mid in ids[:2]:
            card = page.locator(f'#mediaGrid [data-media-id="{mid}"]')
            card.wait_for(state="visible", timeout=8000)
            card.hover()
            card.locator(".card-select-btn").click()
        page.wait_for_function("() => document.querySelectorAll('#mediaGrid .selected').length === 2", timeout=5000)
        page.keyboard.press("Escape")
        page.wait_for_function("() => document.querySelectorAll('#mediaGrid .selected').length === 0", timeout=5000)
        assert not vis(page, "#bulkBar"), "F024: bulk bar still shown after Esc"
        browser.close()


def test_f025_escape_closes_theme_popover(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        login_ui(page, srv.base)
        page.locator('[data-testid="btn-themepicker"]').click()
        opened = "() => { const pop = document.getElementById('themePopover'); return !!pop && !pop.hidden && pop.getClientRects().length > 0; }"
        page.wait_for_function(opened, timeout=5000)
        page.keyboard.press("Escape")
        page.wait_for_function("o => !(" + opened + ")()", arg=None, timeout=5000)
        assert vis(page, "#appShell")
        browser.close()


def test_f026_escape_closes_studio_recent_projects_popover(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        api.post("/api/v1/studio/projects", {"name": uid("proj")})
        nav(page, "nav-studio")
        page.locator("#stProjListNewBtn").click()
        # A new project opens the media picker; close it to start with an empty project.
        picker = page.locator(".stp-window")
        picker.wait_for(state="visible", timeout=10000)
        page.locator('[data-testid="studio-picker-cancel"]').click()
        picker.wait_for(state="detached", timeout=10000)
        btn = page.locator("#stRecentProjectsBtn")
        btn.wait_for(state="visible", timeout=10000)
        btn.click()
        pop_open = "() => { const e = document.getElementById('stProjectsPanel'); return !!e && e.getClientRects().length > 0; }"
        page.wait_for_function(pop_open, timeout=5000)
        page.keyboard.press("Escape")
        page.wait_for_function("f => !(" + pop_open + ")()", arg=None, timeout=5000)
        assert active_view(page) == "studio", "F026: Esc left the studio"
        browser.close()


# ── Outside click ────────────────────────────────────────────────────────────

def test_f027_unchanged_photo_editor_closes_on_outside_click(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        mid = upload_photo(api, tmp_path, uid("f027"))
        page.reload()
        open_card(page, mid)
        page.locator('[data-testid="ql-photo-edit"]').click()
        wait_vis(page, "#qlPhotoEditDock")
        # Click the empty backdrop of the overlay, away from the photo and docks.
        page.mouse.click(5, 450)
        wait_until(page, lambda: not vis(page, "#qlPhotoEditDock"), what="F027: outside click closes unchanged editor")
        browser.close()


def test_f028_tilt_panel_closes_on_outside_click(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        mid = upload_photo(api, tmp_path, uid("f028"))
        page.reload()
        open_card(page, mid)
        page.locator('[data-testid="ql-photo-edit"]').click()
        wait_vis(page, "#qlPhotoEditDock")
        page.locator('[data-testid="btn-phototooltilt"]').click()
        panel = "() => Array.from(document.querySelectorAll('[class*=tilt]')).some(e => !e.hidden && e.getClientRects().length > 0 && e.querySelector('input'))"
        page.wait_for_function(panel, timeout=5000)
        page.mouse.click(5, 450)
        page.wait_for_function("f => !(" + panel + ")()", arg=None, timeout=5000)
        assert vis(page, "#qlPhotoEditDock"), "F028: outside click closed the editor instead of only the tilt panel"
        browser.close()

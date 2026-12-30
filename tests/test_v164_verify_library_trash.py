"""v1.6.4 result verification: version label, library count/density/timeline/select-all, trash.

Audit items: F096 F099 F100 F101 F102 F103 F104 F105 F107 F108.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from verify119_helpers import (
    _Server, _launch, db_rows, login_ui, nav, uid, visible_cards, wait_cards, wait_until,
)
from test_v164_verify_filters import reload_app, up_photo, up_video

ROOT = Path(__file__).resolve().parents[1]


# ── F096: version label is right from the first paint ───────────────────────

def test_f096_version_label_correct_from_start(tmp_path: Path) -> None:
    version = (ROOT / "VERSION").read_text().strip()
    html = (ROOT / "app" / "static" / "index.html").read_text()
    import re
    side = re.search(r'id="sidebarVersionBtn"[^>]*>([^<]*)<', html).group(1).strip()
    admin = re.search(r'id="adminVersionBtn"[^>]*>([^<]*)<', html).group(1).strip()
    assert side == f"v{version}", f"F096: sidebar HTML shows {side}, VERSION is {version}"
    assert admin.startswith(f"v{version}"), f"F096: admin HTML shows {admin}, VERSION is {version}"
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        login_ui(page, srv.base)
        health = page.request.get(srv.base + "/healthz").json()
        assert str(health.get("version", version)) == version
        page.wait_for_function("v => document.getElementById('sidebarVersionBtn').textContent.trim() === v",
                               arg=f"v{version}", timeout=5000)
        browser.close()


# ── F099: library count stays the same while scrolling ──────────────────────

def test_f099_library_count_constant_while_scrolling(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        ids = [up_photo(api, tmp_path, uid("cnt")) for _ in range(40)]
        reload_app(page)
        total = len(api.media_ids())
        assert total == len(ids)
        page.wait_for_function("n => document.getElementById('viewCount').textContent.trim().startsWith(String(n))",
                               arg=total, timeout=10000)
        seen = {page.locator("#viewCount").inner_text().strip()}
        for _ in range(8):
            page.mouse.move(700, 500)
            page.mouse.wheel(0, 1500)
            page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
            seen.add(page.locator("#viewCount").inner_text().strip())
        assert len(seen) == 1 and str(total) in next(iter(seen)), f"F099: count changed while scrolling: {seen}"
        browser.close()


# ── F100: thumbnail size (density) can be adjusted ──────────────────────────

def test_f100_density_slider_changes_thumbnail_size(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        for _ in range(6):
            up_photo(api, tmp_path, uid("den"))
        reload_app(page)
        page.wait_for_selector("#mediaGrid [data-media-id]", timeout=10000)

        def card_w():
            return page.evaluate("() => document.querySelector('#mediaGrid [data-media-id]').getBoundingClientRect().width")

        slider = page.locator("#densitySlider")
        slider.fill("2")
        slider.dispatch_event("input")
        page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
        big = card_w()
        slider.fill("8")
        slider.dispatch_event("input")
        page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
        small = card_w()
        assert small > big * 1.2, f"F100: slider 2 (small) width {big:.0f} vs slider 8 (large) width {small:.0f}"
        page.reload()
        page.wait_for_selector("#mediaGrid [data-media-id]", timeout=10000)
        assert page.locator("#densitySlider").input_value() == "8", "F100: density not remembered after reload"
        browser.close()


# ── F101: right-side date timeline shows dates ──────────────────────────────

def test_f101_date_timeline_shows_dates(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        ids = [up_photo(api, tmp_path, uid("tl")) for _ in range(30)]
        # Spread items across months so the timeline has several dates.
        for i, mid in enumerate(ids):
            db_rows(srv, "SELECT 1")
            from verify119_helpers import db_exec
            db_exec(srv, "UPDATE media_items SET taken_at = ?, created_at = ? WHERE id = ?",
                    (f"2026-{1 + i % 9:02d}-1{i % 9}T10:00:00", f"2026-{1 + i % 9:02d}-1{i % 9}T10:00:00", mid))
        reload_app(page)
        page.wait_for_selector("#mediaGrid [data-media-id]", timeout=10000)
        bar = page.locator("#timelineScrubber")
        bar.wait_for(state="visible", timeout=5000)
        text = page.evaluate("() => document.getElementById('timelineScrubber').textContent")
        labels = page.evaluate("() => Array.from(document.querySelectorAll('#timelineScrubber *')).map(e => e.textContent.trim()).filter(Boolean)")
        assert any(any(ch.isdigit() for ch in t) for t in labels) or any(ch.isdigit() for ch in text), \
            f"F101: timeline shows no dates: {labels[:10]} {text[:100]!r}"
        browser.close()


def trash(api, mid):
    api.delete(f"/api/media/{mid}")


def selected_ids(page, grid):
    return set(page.evaluate(
        "g => Array.from(document.querySelectorAll(g + ' .media-card.selected[data-media-id]')).map(c => c.getAttribute('data-media-id'))", grid))


def trashed_ids(srv):
    return {r["id"] for r in db_rows(srv, "SELECT id FROM media_items WHERE deleted_at IS NOT NULL")}


# ── F102: Ctrl+A selects every visible item ─────────────────────────────────

def test_f102_ctrl_a_selects_all_visible(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        ids = {up_photo(api, tmp_path, uid("sa")) for _ in range(5)}
        reload_app(page)
        wait_cards(page, list(ids))
        page.locator("#viewCount").click()  # focus outside inputs
        page.keyboard.press("Control+a")
        wait_until(page, lambda: selected_ids(page, "#mediaGrid") == ids, what="all selected")
        assert page.locator("#bulkCount").inner_text().strip().startswith("5"), page.locator("#bulkCount").inner_text()
        browser.close()


# ── F103: trash restores several selected items at once ─────────────────────

def test_f103_trash_multi_select_restore(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        ids = [up_photo(api, tmp_path, uid("tr")) for _ in range(3)]
        for mid in ids:
            trash(api, mid)
        reload_app(page)
        nav(page, "nav-trash")
        wait_cards(page, ids, grid="#trashGrid")
        page.locator("#trashGrid .card-select-btn").first.click()
        page.locator("#viewCount").click()
        page.keyboard.press("Control+a")
        wait_until(page, lambda: selected_ids(page, "#trashGrid") == set(ids), what="trash all selected")
        wait_until(page, lambda: page.locator("#bulkRestoreBtn").is_visible(), what="restore button visible")
        page.locator("#bulkRestoreBtn").click()
        wait_until(page, lambda: trashed_ids(srv) == set(), what="all restored in DB")
        nav(page, "nav-library")
        wait_cards(page, ids)
        browser.close()


# ── F104: clicking a trash item opens a preview ─────────────────────────────

def test_f104_trash_item_click_opens_preview(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        mid = up_photo(api, tmp_path, uid("tp"))
        trash(api, mid)
        reload_app(page)
        nav(page, "nav-trash")
        card = page.locator(f'#trashGrid [data-media-id="{mid}"]')
        card.wait_for(state="visible", timeout=5000)
        card.click()
        page.wait_for_function("() => { const o = document.getElementById('quickLookOverlay'); return o && !o.hidden; }", timeout=5000)
        img_ok = page.evaluate("""() => {
            const im = document.querySelector('#quickLookOverlay img:not([hidden])');
            return !!im && im.getBoundingClientRect().width > 50 && (im.complete ? im.naturalWidth > 0 : true);
        }""")
        assert img_ok, "F104: trash preview opened but shows no image"
        assert trashed_ids(srv) == {mid}, "F104: preview must not restore the item"
        browser.close()


# ── F105: trash sorting works ──────────────────────────────────────────────

def test_f105_trash_sort(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        ids = [up_photo(api, tmp_path, uid("ts"), size=s) for s in ("320x240", "640x480", "960x720")]
        for mid in ids:
            trash(api, mid)
        reload_app(page)
        nav(page, "nav-trash")
        wait_cards(page, ids, grid="#trashGrid")
        for sort in ("size", "size_asc", "oldest", "newest"):
            page.locator("#sortSelect").select_option(sort)
            expected = api.media_ids(trashed=True, sort=sort)
            wait_until(page, lambda: visible_cards(page, "#trashGrid") == expected, what=f"trash sorted {sort}")
        by_size = api.media_ids(trashed=True, sort="size")
        assert by_size == list(reversed(api.media_ids(trashed=True, sort="size_asc"))), "F105: size sorts not opposite"
        browser.close()


# ── F107: entering trash starts at the top ──────────────────────────────────

def test_f107_trash_opens_scrolled_to_top(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 700})
        api = login_ui(page, srv.base)
        ids = [up_photo(api, tmp_path, uid("sc")) for _ in range(40)]
        for mid in ids:
            trash(api, mid)
        reload_app(page)
        # Scroll down inside the trash itself, leave, and come back.
        nav(page, "nav-trash")
        wait_cards(page, ids, grid="#trashGrid")
        page.mouse.move(700, 500)
        for _ in range(6):
            page.mouse.wheel(0, 2000)
        scrolled = wait_until(page, lambda: page.evaluate("() => window.scrollY") > 100, what="trash scrolled down")
        nav(page, "nav-library")
        nav(page, "nav-trash")
        wait_cards(page, ids, grid="#trashGrid")
        top = page.evaluate("() => window.scrollY")
        first_top = page.evaluate("() => document.querySelector('#trashGrid [data-media-id]').getBoundingClientRect().top")
        assert top <= 5, f"F107: trash opened scrolled to {top} (library was {scrolled})"
        assert first_top >= 0, f"F107: first trash card above viewport ({first_top})"
        browser.close()


# ── F108: right-click menus offer the main actions in trash, collections, people ──

def menu_labels(page, sel):
    page.locator(sel).first.wait_for(state="visible", timeout=5000)
    return page.evaluate("s => Array.from(document.querySelectorAll(s + ' [role=menuitem], ' + s + ' button')).map(b => b.textContent.trim())", sel)


@pytest.mark.ui_v164
def test_f108_context_menus_trash_collections_people(tmp_path: Path) -> None:
    from test_v164_verify_confirm_undo import _seed_person
    from verify119_helpers import owner_id
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        owner = owner_id(srv)
        mid = up_photo(api, tmp_path, uid("cm"))
        keep = up_photo(api, tmp_path, uid("ck"))
        pid, _ = _seed_person(srv, owner, keep, uid("cp"))
        from test_v164_verify_people_search import ensure_visible
        ensure_visible(srv, owner, keep, pid)
        col = api.post("/api/collections", {"name": uid("col")})
        col_id = col["id"] if isinstance(col, dict) and "id" in col else col["collection"]["id"]
        trash(api, mid)
        reload_app(page)

        # Trash: restore via right-click menu really restores.
        nav(page, "nav-trash")
        card = page.locator(f'#trashGrid [data-media-id="{mid}"]')
        card.wait_for(state="visible", timeout=5000)
        card.click(button="right")
        labels = menu_labels(page, "#mediaCardMenu")
        assert "복원" in labels and "미리보기" in labels, f"F108 trash menu: {labels}"
        page.locator("#mediaCardMenu .vp-context-item", has_text="복원").click()
        wait_until(page, lambda: mid not in trashed_ids(srv), what="restored from trash menu")

        # Collections: right-click on a collection card offers rename.
        nav(page, "nav-collections")
        ccard = page.locator(f'#collectionsGrid [data-collection-id="{col_id}"]')
        ccard.wait_for(state="visible", timeout=5000)
        ccard.click(button="right")
        labels = menu_labels(page, ".vp-context-menu")
        assert "이름 바꾸기" in labels, f"F108 collection menu: {labels}"
        page.keyboard.press("Escape")

        # People: right-click on a person card opens person management.
        nav(page, "nav-people")
        pcard = page.locator(f'#peopleNamedGrid .kp-person-card[data-person-id="{pid}"]')
        pcard.wait_for(state="visible", timeout=5000)
        pcard.click(button="right")
        page.locator(".kp-person-actions-popover").wait_for(state="visible", timeout=5000)
        assert page.locator(".kp-person-actions-popover .kp-pop-input-row input").count() == 1, "F108: person menu lacks rename"
        browser.close()

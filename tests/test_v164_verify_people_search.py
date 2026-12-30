"""v1.6.4 result verification: people filters/search and similar videos.

Audit items: F074 F075 F076 F091 F092 F093.
Outcomes: which cards/people are actually shown, compared with DB/API truth.
"""
from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from verify119_helpers import (
    _Server, _launch, db_exec, db_rows, login_ui, nav, owner_id, uid, visible_cards,
    wait_cards, wait_until,
)
from test_v164_verify_filters import reload_app, up_photo, up_video
from test_v164_verify_confirm_undo import _seed_person

pytestmark = pytest.mark.ui_v164


def person_cards(page, grid="#peopleNamedGrid") -> list[str]:
    return page.evaluate(
        "g => Array.from(document.querySelectorAll(g + ' .kp-person-card')).map(c => c.getAttribute('data-person-id'))",
        grid,
    )


def add_face(srv, owner, media_id, pid):
    import numpy as np
    from app.face_engine import pack_embedding
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    fid = uuid.uuid4().hex
    vec = np.random.default_rng(1).normal(size=512)
    db_exec(srv,
            "INSERT INTO media_faces (id, media_id, owner_id, person_id, bbox_x, bbox_y, bbox_w, bbox_h, score, embedding, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 0.2, 0.2, 0.3, 0.3, 0.99, ?, ?, ?)",
            (fid, media_id, owner, pid, pack_embedding(vec), now, now))
    return fid


def ensure_visible(srv, owner, media_id, pid, extra=2):
    """v1.7.1 hides people with fewer than 3 faces; give seeded people enough faces."""
    for _ in range(extra):
        add_face(srv, owner, media_id, pid)


# ── F074: a selected person combines with the other library filters ─────────

def test_f074_person_filter_combines_with_kind_filter(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        owner = owner_id(srv)
        photo = up_photo(api, tmp_path, uid("pp"))
        video = up_video(api, tmp_path, uid("pv"), dur=2.0)
        other = up_photo(api, tmp_path, uid("po"))
        pid, _ = _seed_person(srv, owner, photo, uid("alice"))
        add_face(srv, owner, video, pid)
        ensure_visible(srv, owner, photo, pid, extra=1)
        reload_app(page)
        page.locator("#searchInput").click()
        chip = page.locator(f'#searchPeoplePopover .kp-search-person-chip[data-person-id="{pid}"]')
        chip.wait_for(state="visible", timeout=5000)
        chip.click()
        wait_cards(page, [photo, video])
        page.keyboard.press("Escape")
        page.locator('[data-testid="btn-chip-3"]').click()  # 사진
        wait_cards(page, [photo])
        api_ids = set(api.media_ids(person_ids=pid, kinds="photo"))
        ids = set(visible_cards(page))
        assert ids == api_ids == {photo}, f"F074: person+photo filter showed {ids}, API {api_ids}"
        assert other not in ids and video not in ids
        browser.close()


# ── F075 / F076: similar videos are videos only and respect filters ─────────

def _open_similar(page, title):
    card = page.locator(f'#mediaGrid [data-media-id]').filter(has_text=title).first
    card.dblclick()
    page.locator("#quickLookOverlay").wait_for(state="visible", timeout=5000)
    page.locator("#qlSimilarBtn").click()
    page.wait_for_selector("#similarResultBanner:not([hidden])", timeout=10000)


def test_f075_f076_similar_videos_only_and_filtered(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        src_name = uid("simsrc")
        src = up_video(api, tmp_path, src_name, dur=2.0)
        land = up_video(api, tmp_path, uid("land"), dur=2.0, size="640x360")
        port = up_video(api, tmp_path, uid("port"), dur=2.0, size="360x640")
        photo = up_photo(api, tmp_path, uid("sphoto"))
        reload_app(page)
        title = db_rows(srv, "SELECT title FROM media_items WHERE id = ?", (src,))[0]["title"]
        _open_similar(page, title)
        page.wait_for_function("() => document.querySelectorAll('#mediaGrid [data-media-id]').length > 0")
        shown = set(visible_cards(page))
        assert photo not in shown, f"F076: similar results for a video include a photo: {shown}"
        assert shown <= {land, port}, f"F076: unexpected similar items {shown}"
        assert {land, port} <= shown, f"F076: similar videos missing: {shown}"
        # F076: results are laid out as a grid (more than one column on a wide screen).
        cols = page.evaluate("""() => {
            const tops = Array.from(document.querySelectorAll('#mediaGrid [data-media-id]')).map(c => Math.round(c.getBoundingClientRect().top));
            return tops.filter(t => t === tops[0]).length;
        }""")
        assert cols >= 2, f"F076: similar results not in a grid ({cols} per row)"
        # F075: orientation filter narrows similar results.
        from test_v164_verify_filters import pick
        pick(page, "orientations", "vertical")
        wait_cards(page, [port])
        assert set(visible_cards(page)) == {port}, "F075: vertical filter on similar results"
        browser.close()


# ── F092: search on the People view filters the people list by name ─────────

def test_f092_people_search_filters_people_list(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        owner = owner_id(srv)
        tag = uid("n")[-6:]
        m1 = up_photo(api, tmp_path, uid("f1"))
        m2 = up_photo(api, tmp_path, uid("f2"))
        a, _ = _seed_person(srv, owner, m1, f"Alice{tag}")
        b, _ = _seed_person(srv, owner, m2, f"Bob{tag}")
        ensure_visible(srv, owner, m1, a)
        ensure_visible(srv, owner, m2, b)
        reload_app(page)
        nav(page, "nav-people")
        wait_until(page, lambda: set(person_cards(page)) == {a, b}, what="both people listed")
        page.locator("#searchInput").fill(f"alice{tag}")
        wait_until(page, lambda: person_cards(page) == [a], what="only Alice after search")
        page.locator("#searchInput").fill("")
        wait_until(page, lambda: set(person_cards(page)) == {a, b}, what="both after clearing search")
        browser.close()

# ── F091: person suggestions are readable and selectable with arrow keys ────

def _lum(rgb):
    def ch(c):
        c = c / 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = rgb
    return 0.2126 * ch(r) + 0.7152 * ch(g) + 0.0722 * ch(b)


def _contrast(page, sel):
    return page.evaluate("""sel => {
        const el = document.querySelector(sel);
        const parse = s => (s.match(/[\\d.]+/g) || []).map(Number);
        const fg = parse(getComputedStyle(el).color);
        let bg = [255, 255, 255], n = el;
        while (n) {
            const c = parse(getComputedStyle(n).backgroundColor);
            if (c.length >= 3 && (c.length < 4 || c[3] > 0.5)) { bg = c; break; }
            n = n.parentElement;
        }
        const fs = parseFloat(getComputedStyle(el).fontSize);
        const r = el.getBoundingClientRect();
        return { fg: fg.slice(0, 3), bg: bg.slice(0, 3), fs, w: r.width, h: r.height, text: el.textContent.trim() };
    }""", sel)


def test_f091_person_suggestions_readable_and_arrow_selectable(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        owner = owner_id(srv)
        tag = uid("s")[-6:]
        ids = []
        for nm in ("Anna", "Anne", "Carl"):
            m = up_photo(api, tmp_path, uid("sg"))
            pid = _seed_person(srv, owner, m, nm + tag)[0]
            ensure_visible(srv, owner, m, pid)
            ids.append(pid)
        reload_app(page)
        page.locator("#searchInput").click()
        page.locator("#searchPeoplePopover .kp-search-person-chip").first.wait_for(state="visible", timeout=5000)
        chips = page.locator("#searchPeoplePopover .kp-search-person-chip")
        assert chips.count() == 3, f"F091: expected 3 suggestions, got {chips.count()}"
        for i in range(3):
            sel = f"#searchPeoplePopover .kp-search-person-chip:nth-of-type({i + 1}) .kp-search-chip-name"
            info = _contrast(page, sel)
            l1, l2 = sorted([_lum(info["fg"]), _lum(info["bg"])], reverse=True)
            ratio = (l1 + 0.05) / (l2 + 0.05)
            assert info["fs"] >= 12, f"F091: suggestion text too small {info}"
            assert ratio >= 4.5, f"F091: suggestion contrast {ratio:.2f} {info}"
            assert info["w"] > 0 and info["h"] > 0 and info["text"], f"F091: suggestion not visible {info}"
        order = page.evaluate("() => Array.from(document.querySelectorAll('#searchPeoplePopover .kp-search-person-chip')).map(c => c.getAttribute('data-person-id'))")
        page.keyboard.press("ArrowDown")
        page.keyboard.press("ArrowDown")
        active = page.evaluate("() => { const c = document.querySelector('#searchPeoplePopover .kp-search-person-chip.kb-active'); return c && c.getAttribute('data-person-id'); }")
        assert active == order[1], f"F091: two ArrowDown should highlight the 2nd suggestion, got {active} in {order}"
        page.keyboard.press("Enter")
        wait_until(page, lambda: page.locator(f'#searchPersonPills [data-person-id="{order[1]}"]').count() >= 1
                   or page.locator("#searchPersonPills .kp-search-person-pill").count() >= 1, what="person pill after Enter")
        expected = set(api.media_ids(person_ids=order[1]))
        wait_cards(page, list(expected))
        assert expected, "F091: chosen person has no media"
        browser.close()


# ── F093: renaming a person updates the quick person filter right away ──────

def test_f093_rename_updates_quick_person_filter(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        owner = owner_id(srv)
        tag = uid("r")[-6:]
        m = up_photo(api, tmp_path, uid("rn"))
        pid, _ = _seed_person(srv, owner, m, f"Old{tag}")
        ensure_visible(srv, owner, m, pid)
        reload_app(page)
        nav(page, "nav-people")
        card = page.locator(f'#peopleNamedGrid .kp-person-card[data-person-id="{pid}"]')
        card.wait_for(state="visible", timeout=5000)
        card.click()
        page.locator("#personDetailActionsBtn").click()
        inp = page.locator(".kp-person-actions-popover .kp-pop-input-row input")
        inp.wait_for(state="visible", timeout=5000)
        inp.fill(f"New{tag}")
        page.locator(".kp-person-actions-popover .kp-pop-input-row button").click()
        wait_until(page, lambda: db_rows(srv, "SELECT name FROM people WHERE id = ?", (pid,))[0]["name"] == f"New{tag}",
                   what="rename saved")
        nav(page, "nav-library")
        page.locator("#searchInput").click()
        chip = page.locator(f'#searchPeoplePopover .kp-search-person-chip[data-person-id="{pid}"]')
        chip.wait_for(state="visible", timeout=5000)
        wait_until(page, lambda: f"New{tag}" in chip.inner_text(), what="quick filter shows new name")
        assert f"Old{tag}" not in chip.inner_text(), "F093: quick filter still shows the old name"
        browser.close()

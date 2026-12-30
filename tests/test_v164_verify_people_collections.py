"""v1.6.4 result verification: person detail, hidden people, face detach, collections.

Audit items: F109 F110 F112 F113 F114 F115 F116 F117 F120 F121.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from verify119_helpers import (
    _Server, _launch, db_exec, db_rows, login_ui, nav, owner_id, uid, visible_cards,
    wait_cards, wait_until,
)
from test_v164_verify_filters import reload_app, up_photo, up_video
from test_v164_verify_confirm_undo import _seed_person
from test_v164_verify_people_search import add_face, ensure_visible

pytestmark = pytest.mark.ui_v164


def detail_ids(page):
    return page.locator('#personDetailGrid [data-testid="person-media-card"]').evaluate_all(
        "cards => cards.map(c => c.getAttribute('data-uk-mg-id'))")


def open_person(page, pid):
    nav(page, "nav-people")
    card = page.locator(f'.kp-person-card[data-person-id="{pid}"]')
    card.first.wait_for(state="visible", timeout=5000)
    card.first.click()
    page.locator("#personDetailWrap").wait_for(state="visible", timeout=5000)


def col_id_of(resp):
    return resp["id"] if "id" in resp else resp["collection"]["id"]


def members(srv, cid):
    return {r["media_id"] for r in db_rows(srv, "SELECT media_id FROM collection_items WHERE collection_id = ?", (cid,))}


# ── F109: clicking a photo in person detail opens it large ──────────────────

def test_f109_person_detail_photo_opens_viewer(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        m = up_photo(api, tmp_path, uid("pd"))
        pid, _ = _seed_person(srv, owner_id(srv), m, uid("pdp"))
        ensure_visible(srv, owner_id(srv), m, pid)
        reload_app(page)
        open_person(page, pid)
        wait_until(page, lambda: detail_ids(page) == [m], what="person detail shows its photo")
        page.locator('#personDetailGrid [data-testid="person-media-card-open"]').first.click()
        page.wait_for_function("() => { const o = document.getElementById('quickLookOverlay'); return o && !o.hidden; }", timeout=5000)
        shown = page.evaluate("""() => Array.from(document.querySelectorAll('#quickLookOverlay img'))
            .filter(i => i.getBoundingClientRect().width > 100).map(i => [i.naturalWidth, i.getBoundingClientRect().width])""")
        assert shown, "F109: viewer opened without a large image"
        browser.close()


# ── F110: person detail follows the sort control ───────────────────────────

def test_f110_person_detail_sort(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        owner = owner_id(srv)
        ms = [up_photo(api, tmp_path, uid("ps")) for _ in range(3)]
        pid, _ = _seed_person(srv, owner, ms[0], uid("psp"))
        add_face(srv, owner, ms[1], pid)
        add_face(srv, owner, ms[2], pid)
        for i, mid in enumerate(ms):
            db_exec(srv, "UPDATE media_items SET taken_at = ?, ingested_at = ? WHERE id = ?",
                    (f"2026-0{i + 1}-10T10:00:00", f"2026-0{i + 1}-10T10:00:00", mid))
        reload_app(page)
        open_person(page, pid)
        wait_until(page, lambda: len(detail_ids(page)) == 3, what="3 photos in detail")
        page.locator("#sortSelect").select_option("oldest")
        wait_until(page, lambda: detail_ids(page) == ms, what="oldest first")
        page.locator("#sortSelect").select_option("newest")
        wait_until(page, lambda: detail_ids(page) == list(reversed(ms)), what="newest first")
        browser.close()


# ── F112: when every person is hidden, the message says so ──────────────────

def test_f112_all_hidden_people_message(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        owner = owner_id(srv)
        m = up_photo(api, tmp_path, uid("hd"))
        pid, _ = _seed_person(srv, owner, m, uid("hdp"))
        ensure_visible(srv, owner, m, pid)
        db_exec(srv, "UPDATE people SET is_hidden = 1 WHERE id = ?", (pid,))
        reload_app(page)
        nav(page, "nav-people")
        empty = page.locator("#peopleEmptyState")
        empty.wait_for(state="visible", timeout=5000)
        text = empty.inner_text()
        assert "숨겨져" in text, f"F112: all-hidden message wrong: {text!r}"
        page.locator("#peopleHiddenToggleBtn").click()
        page.locator(f'.kp-person-card[data-person-id="{pid}"]').first.wait_for(state="visible", timeout=5000)
        browser.close()


def face_person(srv, fid):
    return db_rows(srv, "SELECT person_id FROM media_faces WHERE id = ?", (fid,))[0]["person_id"]


def open_face_popover(page, mid, fid):
    nav(page, "nav-library")
    card = page.locator(f'#mediaGrid [data-media-id="{mid}"]')
    card.wait_for(state="visible", timeout=5000)
    card.dblclick()
    page.wait_for_function("() => { const o = document.getElementById('quickLookOverlay'); return o && !o.hidden; }", timeout=5000)
    page.locator("#qlPhotoInfoBtn").click()
    face = page.locator(f'.ql-info-face-btn[data-face-id="{fid}"]')
    face.wait_for(state="visible", timeout=5000)
    face.click()


# ── F113: a wrongly grouped face can be detached or moved to another person ──

def test_f113_detach_and_reassign_face(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        owner = owner_id(srv)
        tag = uid("f")[-5:]
        m1 = up_photo(api, tmp_path, uid("fa"))
        m2 = up_photo(api, tmp_path, uid("fb"))
        m3 = up_photo(api, tmp_path, uid("fc"))
        pa, fa = _seed_person(srv, owner, m1, f"Ann{tag}")
        pb, _ = _seed_person(srv, owner, m3, f"Ben{tag}")
        f2 = add_face(srv, owner, m2, pa)  # wrongly grouped into Ann
        ensure_visible(srv, owner, m1, pa, extra=3)
        ensure_visible(srv, owner, m3, pb, extra=3)
        reload_app(page)

        open_face_popover(page, m2, f2)
        move = page.locator(".kp-face-popover .kp-pop-list-item, .kp-popover .kp-pop-list-item", has_text=f"Ben{tag}")
        move.first.wait_for(state="visible", timeout=5000)
        move.first.click()
        wait_until(page, lambda: face_person(srv, f2) == pb, what="face moved to Ben")
        assert face_person(srv, fa) == pa, "F113: moving one face changed another face"

        page.keyboard.press("Escape")
        page.reload()
        page.wait_for_selector("#appShell", state="visible")
        open_face_popover(page, m2, f2)
        det = page.locator(".kp-pop-list-item", has_text="분리")
        det.first.wait_for(state="visible", timeout=5000)
        det.first.click()
        wait_until(page, lambda: face_person(srv, f2) != pb, what="face detached from Ben")
        browser.close()


def select_card(page, mid):
    page.locator(f'#mediaGrid [data-media-id="{mid}"] .card-select-btn').click()
    page.locator("#bulkBar").wait_for(state="visible", timeout=5000)


def collection_names(srv):
    return {r["name"]: r["id"] for r in db_rows(srv, "SELECT id, name FROM collections")}


# ── F114: create a new collection straight from the picker ──────────────────

def test_f114_picker_creates_new_collection(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        m = up_photo(api, tmp_path, uid("nc"))
        reload_app(page)
        wait_cards(page, [m])
        select_card(page, m)
        page.locator("#bulkCollectionBtn").click()
        new_name = uid("새모음")
        page.once("dialog", lambda d: d.accept(new_name))
        page.locator('[data-testid="collection-pick-new"]').click()
        cid = wait_until(page, lambda: collection_names(srv).get(new_name), what="collection created")
        wait_until(page, lambda: m in members(srv, cid), what="item added to new collection")
        browser.close()


# ── F115: an empty collection offers adding items ───────────────────────────

def test_f115_empty_collection_can_add_items(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        m = up_photo(api, tmp_path, uid("ea"))
        cid = col_id_of(api.post("/api/collections", {"name": uid("empty")}))
        reload_app(page)
        nav(page, "nav-collections")
        page.locator(f'#collectionsGrid [data-collection-id="{cid}"]').click()
        btn = page.locator('[data-testid="collection-add-items"]')
        btn.wait_for(state="visible", timeout=5000)
        btn.click()
        # "항목 추가" goes to the library; pick items there and press 컬렉션.
        page.locator(f'#mediaGrid [data-media-id="{m}"]').wait_for(state="visible", timeout=5000)
        select_card(page, m)
        page.locator("#bulkCollectionBtn").click()
        wait_until(page, lambda: m in members(srv, cid), what="item added to empty collection")
        browser.close()


# ── F116: picker shows collections that already contain the item, and removes ─

def test_f116_picker_marks_member_collections_and_removes(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        m = up_photo(api, tmp_path, uid("mm"))
        cid = col_id_of(api.post("/api/collections", {"name": uid("mem")}))
        api.post(f"/api/collections/{cid}/items", {"media_id": m})
        other = col_id_of(api.post("/api/collections", {"name": uid("oth")}))
        assert m in members(srv, cid)
        reload_app(page)
        wait_cards(page, [m])
        select_card(page, m)
        page.locator("#bulkCollectionBtn").click()
        cname = db_rows(srv, "SELECT name FROM collections WHERE id = ?", (cid,))[0]["name"]
        oname = db_rows(srv, "SELECT name FROM collections WHERE id = ?", (other,))[0]["name"]
        row = page.locator(".col-pick-row", has_text=cname)
        row.wait_for(state="visible", timeout=5000)
        assert "is-member" in (row.get_attribute("class") or ""), "F116: containing collection not marked"
        orow = page.locator(".col-pick-row", has_text=oname)
        assert "is-member" not in (orow.get_attribute("class") or ""), "F116: non-member marked"
        row.click()
        wait_until(page, lambda: m not in members(srv, cid), what="removed from collection via picker")
        browser.close()


# ── F117: double-clicking a collection card does not open a photo inside ────

def test_f117_collection_double_click_does_not_open_photo(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        ms = [up_photo(api, tmp_path, uid("dc")) for _ in range(4)]
        cid = col_id_of(api.post("/api/collections", {"name": uid("dbl")}))
        for m in ms:
            api.post(f"/api/collections/{cid}/items", {"media_id": m})
        reload_app(page)
        nav(page, "nav-collections")
        card = page.locator(f'#collectionsGrid [data-collection-id="{cid}"]')
        card.wait_for(state="visible", timeout=5000)
        card.dblclick()
        wait_cards(page, ms, grid="#collectionMediaGrid")
        page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
        opened = page.evaluate("() => { const o = document.getElementById('quickLookOverlay'); return !!o && !o.hidden; }")
        assert not opened, "F117: double-click on the collection card opened a photo"
        assert page.locator("#viewTitle").inner_text().strip() == db_rows(srv, "SELECT name FROM collections WHERE id = ?", (cid,))[0]["name"]
        browser.close()


# ── F121: a whole collection can be downloaded as ZIP ───────────────────────

def test_f121_collection_zip_download_contains_all_items(tmp_path: Path) -> None:
    import zipfile
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        ms = [up_photo(api, tmp_path, uid("zp")) for _ in range(3)]
        up_photo(api, tmp_path, uid("outside"))
        cid = col_id_of(api.post("/api/collections", {"name": uid("zip")}))
        for m in ms:
            api.post(f"/api/collections/{cid}/items", {"media_id": m})
        reload_app(page)
        nav(page, "nav-collections")
        page.locator(f'#collectionsGrid [data-collection-id="{cid}"]').click()
        wait_cards(page, ms, grid="#collectionMediaGrid")
        with page.expect_download(timeout=20000) as dl:
            page.locator('[data-testid="collection-zip"]').click()
        path = dl.value.path()
        with zipfile.ZipFile(path) as z:
            names = [n for n in z.namelist() if not n.endswith("/")]
            sizes = {n: z.getinfo(n).file_size for n in names}
        assert len(names) == 3, f"F121: zip has {len(names)} files, expected 3: {names}"
        originals = sorted(db_rows(srv, "SELECT plain_size FROM media_items WHERE id IN (?, ?, ?)", tuple(ms))[i]["plain_size"] for i in range(3))
        assert sorted(sizes.values()) == originals, f"F121: zip contents {sorted(sizes.values())} != originals {originals}"
        browser.close()


# ── F120: collection order and cover can be chosen ─────────────────────────
# Not implemented in v1.6.3 (v1.6.0 audit deferred drag order and cover choice);
# kept as xfail so the gap stays visible without breaking the suite.

@pytest.mark.xfail(reason="F120 feature missing: no UI or API to set collection order or cover", strict=True)

def test_f120_collection_order_and_cover(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        m = up_photo(api, tmp_path, uid("cv"))
        cids = []
        for _ in range(3):
            c = col_id_of(api.post("/api/collections", {"name": uid("ord")}))
            api.post(f"/api/collections/{c}/items", {"media_id": m})
            cids.append(c)
        reload_app(page)
        nav(page, "nav-collections")
        page.locator("#collectionsGrid [data-collection-id]").first.wait_for(state="visible", timeout=5000)
        controls = page.evaluate("""() => Array.from(document.querySelectorAll('#collectionsView button, #collectionsView select, #collectionsView [draggable=true], #viewHeader button, #viewHeader select'))
            .filter(e => e.offsetParent !== null)
            .map(e => (e.textContent || '') + ' ' + (e.title || '') + ' ' + (e.getAttribute('aria-label') || ''))""")
        has_order = any(k in t for t in controls for k in ("순서", "정렬")) or page.locator("#collectionsGrid [draggable=true]").count() > 0
        has_cover = any("표지" in t for t in controls)
        assert has_order and has_cover, f"F120: no control to set collection order/cover: {controls}"
        browser.close()

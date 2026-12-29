"""v1.6.4 result verification: library filters, chips, search.

Audit items: F071 F072 F073 F074 F075 F076 F077 F078 F079 F080 F081 F082 F084 F085 F086
F088 F089 F090 F091 F092 F093 F094.
Outcomes: the set of cards actually shown compared with what the API/DB says matches.
"""
from __future__ import annotations

import threading
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from verify119_helpers import (
    _Server, _launch, _make_audio, _make_photo, db_exec, db_rows, login_ui, make_video,
    nav, uid, visible_cards, wait_cards, wait_until,
)


def reload_app(page):
    page.reload()
    page.wait_for_selector("#appShell", state="visible", timeout=15000)
    page.wait_for_selector("#mediaGrid", state="attached", timeout=10000)


def up_photo(api, tmp, name, size="640x480"):
    from PIL import Image
    p = tmp / f"{name}.png"
    _make_photo(p, size=size)
    im = Image.open(p).convert("RGB")
    h = abs(hash(name))
    im.putpixel((0, 0), (h % 256, (h >> 8) % 256, (h >> 16) % 256))  # unique bytes: avoid SHA dedup
    im.save(p)
    return api.upload(p, "image/png")


def up_video(api, tmp, name, **kw):
    from verify119_helpers import unique_copy
    p = tmp / f"{name}.mp4"
    make_video(p, **kw)
    return api.upload(unique_copy(p, tmp / f"u_{name}.mp4"), "video/mp4")


def up_audio(api, tmp, name, dur=3.0):
    p = tmp / f"{name}.mp3"
    _make_audio(p, dur=dur)
    return api.upload(p, "audio/mpeg")


def open_filters(page):
    if page.locator("#filterPopover").is_hidden():
        page.locator('[data-testid="filter-trigger"]').click()
    page.locator("#filterPopover").wait_for(state="visible", timeout=5000)


def pick(page, group, val):
    open_filters(page)
    page.locator(f'[data-testid="filter-pill-{group}-{val}"]').click()


def close_filters(page):
    if page.locator("#filterPopover").is_visible():
        page.keyboard.press("Escape")
        page.locator("#filterPopover").wait_for(state="hidden", timeout=5000)


def chips(page) -> list[str]:
    return page.evaluate("() => Array.from(document.querySelectorAll('#activeFilterChips [data-testid=filter-chip]')).map(c => c.textContent.replace('×','').trim())")


def ids_of(page) -> set[str]:
    return set(visible_cards(page))


def set_favorite(api, mid, fav=True):
    api.patch(f"/api/media/{mid}", {"favorite": fav})


# ── F071: start date after end date shows a warning ──────────────────────────

def test_f071_date_range_warning(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        a = up_photo(api, tmp_path, uid("d1"))
        reload_app(page)
        open_filters(page)
        page.locator("#fltDateFrom").fill("2026-12-20")
        page.locator("#fltDateTo").fill("2026-12-01")
        warn = page.locator('[data-testid="filter-date-warn"]')
        warn.wait_for(state="visible", timeout=5000)
        assert "늦" in warn.inner_text()
        assert a in ids_of(page), "F071: impossible range emptied the list instead of keeping results with a warning"
        browser.close()


# ── F072 / F073: choosing an option applies immediately; active chips removable ─

def test_f072_f073_instant_apply_and_removable_chips(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        photo = up_photo(api, tmp_path, uid("ph"))
        video = up_video(api, tmp_path, uid("vd"), dur=2.0)
        audio = up_audio(api, tmp_path, uid("au"))
        reload_app(page)
        wait_cards(page, [photo, video, audio])
        pick(page, "kinds", "photo")
        # No Apply click: the list must change while the popover is still open.
        wait_cards(page, [photo])
        assert page.locator("#filterPopover").is_visible()
        assert page.locator('[data-testid="btn-filterapply"]').is_hidden(), "F072: Apply button still shown"
        pick(page, "kinds", "video")
        wait_cards(page, [photo, video])
        close_filters(page)
        c = chips(page)
        assert sorted(c) == sorted(["사진", "영상"]), f"F073: chips {c}"
        page.locator('[data-testid="filter-chip"]').filter(has_text="사진").locator('[data-testid="filter-chip-remove"]').click()
        wait_cards(page, [video])
        assert chips(page) == ["영상"], chips(page)
        page.locator('[data-testid="filter-chip-remove"]').click()
        wait_cards(page, [photo, video, audio])
        assert chips(page) == []
        browser.close()


# ── F082: short/long video filters include only videos ───────────────────────

def test_f082_short_long_filters_only_videos(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        short_v = up_video(api, tmp_path, uid("shortv"), dur=3.0)
        short_a = up_audio(api, tmp_path, uid("shorta"), dur=3.0)
        photo = up_photo(api, tmp_path, uid("shp"))
        reload_app(page)
        pick(page, "qualities", "short")
        wait_cards(page, [short_v])
        close_filters(page)
        api_ids = set(api.media_ids(qualities="short"))
        assert api_ids == {short_v}, f"F082: API short filter returned {api_ids}"
        assert short_a not in ids_of(page) and photo not in ids_of(page)
        browser.close()


# ── F084: 1080p+ results only carry 1080p+ badges ────────────────────────────

def test_f084_1080p_filter_badges(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        hd = up_video(api, tmp_path, uid("hd"), dur=2.0, size="1920x1080")
        sd = up_video(api, tmp_path, uid("sd"), dur=2.0, size="1280x720")
        reload_app(page)
        pick(page, "qualities", "1080p")
        wait_cards(page, [hd])
        badges = page.evaluate(
            """() => Array.from(document.querySelectorAll('#mediaGrid [data-media-id]')).map(c => [c.dataset.mediaId, Array.from(c.querySelectorAll('.card-badge')).map(b => b.textContent.trim())])""")
        print("F084", badges, sd)
        for mid, bs in badges:
            assert not any(b.lower() in ("720p", "480p", "sd") for b in bs), f"F084: sub-1080p badge in 1080p+ results: {badges}"
        browser.close()


# ── F078: un-favouriting inside the favourites filter removes the card ───────

def test_f078_unfavorite_in_favorites_filter(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        a = up_photo(api, tmp_path, uid("fa"))
        b = up_photo(api, tmp_path, uid("fb"))
        up_photo(api, tmp_path, uid("fc"))
        set_favorite(api, a)
        set_favorite(api, b)
        reload_app(page)
        pick(page, "states", "favorite")
        wait_cards(page, [a, b])
        close_filters(page)
        card = page.locator(f'#mediaGrid [data-media-id="{a}"]')
        card.hover()
        card.locator('.card-act-btn[title*="즐겨찾기"]').click()
        wait_cards(page, [b])
        count = page.locator("#viewCount").inner_text()
        assert "1" in count, f"F078: count after unfavourite {count!r}"
        browser.close()


# ── F079: adding to a collection inside the uncollected filter removes it ────

def test_f079_collect_in_uncollected_filter(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        a = up_photo(api, tmp_path, uid("ua"))
        b = up_photo(api, tmp_path, uid("ub"))
        col = api.post("/api/collections", {"name": uid("target")})
        cid = col.get("id") or col["collection"]["id"]
        # Uploads land in the default "업로드" collection; take them out so they are uncollected.
        for c in db_rows(srv, "SELECT id FROM collections WHERE name = '업로드'"):
            for m in (a, b):
                r = page.request.delete(srv.base + f"/api/collections/{c['id']}/items?media_id={m}", headers={"X-CSRF-Token": api.csrf})
                assert r.ok, r.text()
        reload_app(page)
        pick(page, "states", "uncollected")
        wait_cards(page, [a, b])
        close_filters(page)
        card = page.locator(f'#mediaGrid [data-media-id="{a}"]')
        card.click(button="right")
        page.locator("#mediaCardMenu .vp-context-item", has_text="컬렉션에 추가").click()
        page.wait_for_selector("#modalLayer:not([hidden])", timeout=5000)
        modal_text = page.locator("#modalLayer").inner_text()
        print("F079 modal", modal_text[:300])
        page.locator("#modalLayer").get_by_text(col.get("name") or "", exact=False).first.click()
        ok = page.locator('#modalLayer button:has-text("추가"), #modalLayer button:has-text("저장")').first
        if ok.count() and ok.is_visible():
            ok.click()
        wait_until(page, lambda: db_rows(srv, "SELECT 1 FROM collection_items WHERE collection_id = ? AND media_id = ?", (cid, a)),
                   what="item added to collection")
        wait_cards(page, [b])
        browser.close()


def search(page, text):
    box_ = page.locator('[data-testid="search-input"]')
    box_.fill(text)
    box_.press("Enter")


def empty_text(page) -> str:
    return page.evaluate("() => { const e = document.getElementById('libraryEmpty'); return e && !e.hidden ? e.innerText.trim() : ''; }")


def scroll_top(page) -> float:
    return page.evaluate("() => { const m = document.getElementById('mainArea') || document.scrollingElement; return Math.max(window.scrollY, m.scrollTop); }")


# ── F077: uploads while a filter is on appear only if they match ─────────────

def test_f077_upload_respects_active_filter(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        audio = up_audio(api, tmp_path, uid("mus"))
        reload_app(page)
        page.locator('[data-testid="btn-chip-4"]').click()  # 음악
        wait_cards(page, [audio])
        from PIL import Image
        ph = tmp_path / f"{uid('newphoto')}.png"
        _make_photo(ph)
        before = {r["id"] for r in db_rows(srv, "SELECT id FROM media_items")}
        page.locator("#uploadFileInput").set_input_files(str(ph))
        new = wait_until(page, lambda: [r["id"] for r in db_rows(srv, "SELECT id FROM media_items") if r["id"] not in before],
                         timeout=30, what="upload stored")
        # Give the UI the chance to (wrongly) insert the photo, then check it did not.
        page.wait_for_function("id => !!document.querySelector('#mediaGrid')", arg=new[0], timeout=5000)
        wait_cards(page, [audio])
        page.locator('[data-testid="btn-chip"]').click()  # 전체
        wait_cards(page, [audio, new[0]])
        browser.close()


# ── F080: a late older list response must not overwrite newer results ────────

def test_f080_late_response_does_not_overwrite_newer_filter(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        photo = up_photo(api, tmp_path, uid("lp"))
        video = up_video(api, tmp_path, uid("lv"), dur=2.0)
        reload_app(page)
        # Simulate a response that was already on its way when the newer filter
        # started: the app aborts the old request, so strip the abort signal and
        # hold the photo answer until the test releases it.
        page.evaluate("""() => {
            const orig = window.fetch;
            window.__photoHeld = 0;
            window.__photoDone = 0;
            window.__releasePhoto = null;
            window.fetch = function (input, init) {
                const url = String(input && input.url ? input.url : input);
                if (url.includes('/api/v1/media') && url.includes('kinds=photo')) {
                    const opts = Object.assign({}, init || {});
                    delete opts.signal;
                    return orig.call(this, input, opts).then(resp => new Promise(resolve => {
                        window.__photoHeld++;
                        window.__releasePhoto = () => { window.__photoDone++; resolve(resp); };
                    }));
                }
                return orig.call(this, input, init);
            };
        }""")
        page.locator('[data-testid="btn-chip-3"]').click()  # 사진 (held)
        page.wait_for_function("() => window.__photoHeld === 1", timeout=10000)
        page.locator('[data-testid="btn-chip-2"]').click()  # 영상 (newer)
        wait_cards(page, [video])
        page.evaluate("() => window.__releasePhoto()")
        page.wait_for_function("() => window.__photoDone === 1", timeout=5000)
        # Wait for the released response to be processed by the page.
        page.evaluate("() => new Promise(res => requestAnimationFrame(() => requestAnimationFrame(() => setTimeout(res, 0))))")
        wait_cards(page, [video])
        assert photo not in ids_of(page), "F080: late photo response replaced the newer video results"
        browser.close()


# ── F081: moving between views keeps showing which filters are on ────────────

def test_f081_active_filter_visible_after_view_change(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        photo = up_photo(api, tmp_path, uid("vp"))
        up_video(api, tmp_path, uid("vv"), dur=2.0)
        reload_app(page)
        pick(page, "kinds", "photo")
        wait_cards(page, [photo])
        close_filters(page)
        nav(page, "nav-collections")
        nav(page, "nav-library")
        page.wait_for_selector("#mediaGrid", state="visible", timeout=8000)
        shown_ids = ids_of(page)
        c = chips(page)
        print("F081", shown_ids, c)
        if shown_ids == {photo}:
            assert "사진" in c, f"F081: photo filter still applied but no chip shows it: {c}"
        else:
            assert "사진" not in c, f"F081: chip shows a filter that is not applied: {c} {shown_ids}"
        browser.close()


# ── F085: changing a filter scrolls back to the top ──────────────────────────

def test_f085_filter_change_scrolls_to_top(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1280, "height": 600})
        api = login_ui(page, srv.base)
        photos = [up_photo(api, tmp_path, uid(f"sp{i}")) for i in range(40)]
        reload_app(page)
        wait_cards(page, photos)
        page.mouse.move(600, 400)
        page.mouse.wheel(0, 4000)
        wait_until(page, lambda: scroll_top(page) > 200, what="scrolled down")
        page.locator('[data-testid="btn-chip-3"]').click()
        wait_until(page, lambda: scroll_top(page) < 5, what="F085: filter change returns to top")
        browser.close()


# ── F086: loading indicator while results are pending ────────────────────────

def test_f086_loading_indicator_while_waiting(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        photo = up_photo(api, tmp_path, uid("ldp"))
        up_video(api, tmp_path, uid("ldv"), dur=2.0)
        reload_app(page)
        gate = threading.Event()

        def slow(route):
            gate.wait(15)
            route.continue_()

        page.route("**/api/v1/media?*kinds=photo*", slow)
        page.locator('[data-testid="btn-chip-3"]').click()
        page.wait_for_function(
            """() => { const g = document.getElementById('mediaGrid');
                 if (g.classList.contains('is-loading')) return true;
                 return Array.from(document.querySelectorAll('[aria-busy=true], .loading-indicator, .list-loading')).some(e => e.getClientRects().length); }""",
            timeout=5000)
        gate.set()
        wait_cards(page, [photo])
        page.wait_for_function("() => !document.getElementById('mediaGrid').classList.contains('is-loading')", timeout=5000)
        browser.close()


# ── F088 / F090 / F094: search with no match shows a fitting empty message ───

def test_f088_f090_f094_search_results_and_empty_message(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        hit = up_photo(api, tmp_path, "zzqx_beach_sunset_" + uid("s"))
        miss = up_photo(api, tmp_path, uid("mountain"))
        reload_app(page)
        search(page, "beach_sunset")
        wait_cards(page, [hit])
        assert miss not in ids_of(page), "F090: unrelated item in search results"
        word = "nomatch" + uid("w").replace("_", "")
        search(page, word)
        wait_cards(page, [])
        page.wait_for_function("() => { const e = document.getElementById('libraryEmpty'); return e && !e.hidden; }", timeout=5000)
        txt = empty_text(page)
        print("F088 empty", txt)
        assert txt, "F088: no empty-state message for a search with no results"
        assert "영상" not in txt.split("\n")[0], f"F094: empty message says videos on the all view: {txt!r}"
        browser.close()


# ── F089: '#travel' search equals the travel tag filter ──────────────────────

def test_f089_hashtag_search_equals_tag_filter(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        tagged = up_photo(api, tmp_path, uid("tg"))
        other = up_photo(api, tmp_path, uid("ot"))
        api.patch(f"/api/media/{tagged}", {"tags": ["travel"]})
        reload_app(page)
        search(page, "#travel")
        wait_cards(page, [tagged])
        by_search = ids_of(page)
        api_tag = set(api.media_ids(tag="travel"))
        print("F089", by_search, api_tag, other)
        assert by_search == api_tag == {tagged}, f"F089: #travel search {by_search} vs tag filter {api_tag}"
        browser.close()

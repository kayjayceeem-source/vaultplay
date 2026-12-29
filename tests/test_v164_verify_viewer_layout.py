"""v1.6.4 result verification: viewer/editor layout, viewer actions, plus D03/D09.

Audit items: F054 F055 F056 F058 F059 F060 F061 F062 F063 D03 D09.
Outcomes: element rectangles (nothing clipped or covered), server favorite/trash/
collection rows, and response headers.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from verify119_helpers import (
    _Server, _launch, _make_photo, click_undo, db_rows, login_ui, make_video, nav,
    uid, wait_until,
)

JS_RECT = """sel => { const e = document.querySelector(sel); if (!e) return null;
  const r = e.getBoundingClientRect(); const cs = getComputedStyle(e);
  return {x: r.x, y: r.y, w: r.width, h: r.height, right: r.right, bottom: r.bottom,
          hidden: e.hidden, display: cs.display, vis: cs.visibility}; }"""


def rect(page, sel):
    return page.evaluate(JS_RECT, sel)


def shown(page, sel) -> bool:
    r = rect(page, sel)
    return bool(r) and not r["hidden"] and r["display"] != "none" and r["vis"] != "hidden" and r["w"] > 0 and r["h"] > 0


JS_CONTENT = """sel => { const e = document.querySelector(sel); if (!e) return null;
  const r = e.getBoundingClientRect();
  const nw = e.naturalWidth || e.videoWidth || r.width, nh = e.naturalHeight || e.videoHeight || r.height;
  const fit = getComputedStyle(e).objectFit;
  let w = r.width, h = r.height;
  if (fit === 'contain' && nw && nh) { const s = Math.min(r.width / nw, r.height / nh); w = nw * s; h = nh * s; }
  const x = r.x + (r.width - w) / 2, y = r.y + (r.height - h) / 2;
  return {x: x, y: y, w: w, h: h, right: x + w, bottom: y + h}; }"""


def content_rect(page, sel):
    """Rectangle of the actually drawn picture inside an <img>/<video> (object-fit: contain)."""
    return page.evaluate(JS_CONTENT, sel)


def inside(inner, outer, tol=1.5) -> bool:
    return (inner["x"] >= outer["x"] - tol and inner["y"] >= outer["y"] - tol
            and inner["right"] <= outer["right"] + tol and inner["bottom"] <= outer["bottom"] + tol)


def overlap_area(a, b) -> float:
    w = min(a["right"], b["right"]) - max(a["x"], b["x"])
    h = min(a["bottom"], b["bottom"]) - max(a["y"], b["y"])
    return max(0.0, w) * max(0.0, h)


def upload_photo(api, tmp_path, name, size="640x480") -> str:
    p = tmp_path / f"{name}.png"
    _make_photo(p, size=size)
    return api.upload(p, "image/png")


def upload_video(api, tmp_path, name, **kw) -> str:
    p = tmp_path / f"{name}.mp4"
    make_video(p, **kw)
    return api.upload(p, "video/mp4")


def reload_app(page):
    page.reload()
    page.wait_for_selector("#appShell", state="visible", timeout=15000)


def open_card(page, mid):
    card = page.locator(f'#mediaGrid [data-media-id="{mid}"]').first
    card.wait_for(state="visible", timeout=10000)
    card.click()
    page.wait_for_selector("#quickLookOverlay", state="visible", timeout=8000)


def open_photo_edit(page, mid):
    open_card(page, mid)
    page.locator('[data-testid="ql-photo-edit"]').click()
    page.wait_for_selector("#qlPhotoEditDock", state="visible", timeout=10000)
    page.wait_for_function("() => { const i = document.getElementById('qlPhotoImg'); return i && i.complete && i.naturalWidth > 0; }", timeout=10000)


def open_video_edit(page, mid):
    open_card(page, mid)
    page.locator('[data-testid="ql-video-edit"]').click()
    page.wait_for_selector("#qlEditDock", state="visible", timeout=10000)


def settled_rect(page, sel, timeout_ms=4000):
    """Wait until the element's rect stops changing (CSS transitions finished)."""
    page.wait_for_function(
        """sel => { const e = document.querySelector(sel); if (!e) return false;
          const r = e.getBoundingClientRect(); const k = [r.x, r.y, r.width, r.height].map(v => v.toFixed(1)).join(',');
          const prev = e.__lastRect; e.__lastRect = k; return prev === k && r.width > 0; }""",
        arg=sel, timeout=timeout_ms, polling=150)
    return rect(page, sel)


# ── F054: a rotated photo stays fully inside the edit area ───────────────────

def test_f054_rotated_photo_fits_edit_area(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1280, "height": 800})
        api = login_ui(page, srv.base)
        mid = upload_photo(api, tmp_path, uid("land"), size="1200x600")
        reload_app(page)
        open_photo_edit(page, mid)
        page.locator('[data-testid="photo-tool-rotate"]').click()
        img = settled_rect(page, "#qlPhotoImg")
        stage = rect(page, "#qlPhotoStage")
        view = rect(page, "#qlPhotoViewport")
        area = view if view and view["h"] > 0 else stage
        print("F054", img, area)
        assert inside(img, area, tol=2), f"F054: rotated photo {img} spills out of edit area {area}"
        browser.close()


# ── F055: the photo backdrop stays inside the viewer bounds ──────────────────

def test_f055_photo_backdrop_inside_viewer(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1280, "height": 800})
        api = login_ui(page, srv.base)
        mid = upload_photo(api, tmp_path, uid("port"), size="600x1200")
        reload_app(page)
        open_card(page, mid)
        settled_rect(page, "#qlPhotoImg")
        img = content_rect(page, "#qlPhotoImg")
        stage = rect(page, "#qlPhotoStage")
        sheet = rect(page, "#quickLookSheet")
        print("F055", img, stage, sheet)
        assert inside(stage, sheet, tol=2), f"F055: photo stage {stage} exceeds viewer sheet {sheet}"
        assert inside(img, sheet, tol=2), f"F055: photo {img} exceeds viewer sheet {sheet}"
        open_photo_edit(page, mid) if False else None
        browser.close()


# ── F056: adjustment panels do not cover the photo ───────────────────────────

def test_f056_adjust_panel_does_not_cover_photo(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1280, "height": 800})
        api = login_ui(page, srv.base)
        mid = upload_photo(api, tmp_path, uid("adj"), size="900x700")
        reload_app(page)
        open_photo_edit(page, mid)
        for tool, panel in (('[data-testid="btn-phototoolcolor"]', "#photoColorPopup"),
                            ('[data-testid="photo-edit-blur"]', "#photoBlurPopup")):
            if not page.locator(tool).count():
                tool = '[data-testid="photo-tool-blur"]'
            page.locator(tool).first.click()
            page.wait_for_selector(panel, state="visible", timeout=5000)
            pr = settled_rect(page, panel)
            settled_rect(page, "#qlPhotoImg")
            img = content_rect(page, "#qlPhotoImg")
            ov = overlap_area(pr, img)
            print("F056", panel, pr, img, ov)
            assert ov < 0.01 * img["w"] * img["h"], f"F056: {panel} covers {ov:.0f}px^2 of the photo"
            page.keyboard.press("Escape")
            page.wait_for_selector(panel, state="hidden", timeout=5000)
        browser.close()


# ── F058: video edit toolbar and trim panel do not cover the video ───────────

def test_f058_video_edit_panels_do_not_cover_video(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1280, "height": 800})
        api = login_ui(page, srv.base)
        mid = upload_video(api, tmp_path, uid("vedit"), dur=6.0)
        reload_app(page)
        open_video_edit(page, mid)
        page.locator('[data-testid="video-tool-trim"]').click()
        page.locator("#edTrimStartInput").wait_for(state="visible", timeout=5000)
        settled_rect(page, "#qlVideoEl")
        vid = content_rect(page, "#qlVideoEl")
        for sel in ("#edToolsBar", "#qlEditDock", "#qlEditTimeline"):
            if not shown(page, sel):
                continue
            r = rect(page, sel)
            ov = overlap_area(r, vid)
            print("F058", sel, r, vid, ov)
            assert ov < 0.01 * vid["w"] * vid["h"], f"F058: {sel} covers {ov:.0f}px^2 of the video {vid}"
        browser.close()


# ── F059: photo viewer uses 85-90% of the screen, no crop, controls outside ──

def test_f059_photo_viewer_size_no_crop_controls_outside(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        vw, vh = 1440, 900
        page = browser.new_page(viewport={"width": vw, "height": vh})
        api = login_ui(page, srv.base)
        mid = upload_photo(api, tmp_path, uid("qv"), size="900x1200")
        reload_app(page)
        open_card(page, mid)
        sheet = settled_rect(page, "#quickLookSheet")
        settled_rect(page, "#qlPhotoImg")
        img = content_rect(page, "#qlPhotoImg")
        frac_w, frac_h = sheet["w"] / vw, sheet["h"] / vh
        print("F059 sheet", sheet, frac_w, frac_h, "img", img)
        assert 0.84 <= max(frac_w, frac_h) and frac_w <= 0.91 and frac_h <= 0.91, f"F059: viewer is {frac_w:.2f} x {frac_h:.2f} of the screen"
        nat = page.evaluate("() => { const i = document.getElementById('qlPhotoImg'); return [i.naturalWidth, i.naturalHeight, getComputedStyle(i).objectFit]; }")
        ratio_img = img["w"] / img["h"]
        ratio_nat = nat[0] / nat[1]
        assert abs(ratio_img - ratio_nat) / ratio_nat < 0.02, f"F059: photo cropped: shown ratio {ratio_img:.3f} vs natural {ratio_nat:.3f} ({nat})"
        assert inside(img, sheet, tol=2), f"F059: photo {img} extends outside viewer {sheet}"
        controls = page.evaluate(
            """() => Array.from(document.querySelectorAll('#qlPhotoControls button, #quickLookSheet .ql-photo-topbar button'))
                 .filter(b => b.getClientRects().length && getComputedStyle(b).visibility !== 'hidden')
                 .map(b => { const r = b.getBoundingClientRect(); return {id: b.id || b.dataset.testid, x: r.x, y: r.y, right: r.right, bottom: r.bottom, w: r.width, h: r.height}; })""")
        covering = [c["id"] for c in controls if overlap_area(c, img) > 0.5 * c["w"] * c["h"]]
        print("F059 controls", [c["id"] for c in controls], "covering", covering)
        assert not covering, f"F059: controls cover the photo: {covering}"
        browser.close()


# ── F060: a portrait video is fully visible in the viewer ────────────────────

def test_f060_portrait_video_fully_visible(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1280, "height": 720})
        api = login_ui(page, srv.base)
        mid = upload_video(api, tmp_path, uid("portrait"), dur=3.0, size="540x960")
        reload_app(page)
        open_card(page, mid)
        page.wait_for_function("() => { const v = document.getElementById('qlVideoEl'); return v && v.videoWidth > 0; }", timeout=10000)
        settled_rect(page, "#qlVideoEl")
        vid = content_rect(page, "#qlVideoEl")
        stage = rect(page, "#qlVideoStage")
        sheet = rect(page, "#quickLookSheet")
        print("F060", vid, stage, sheet)
        assert inside(vid, sheet, tol=2), f"F060: portrait video {vid} extends outside viewer {sheet}"
        assert vid["bottom"] <= 720 + 1 and vid["y"] >= -1, f"F060: video outside the screen {vid}"
        ratio = vid["w"] / vid["h"]
        assert abs(ratio - 540 / 960) < 0.03, f"F060: video box ratio {ratio:.3f} != 0.5625"
        browser.close()


def current_title(page) -> str:
    """Title shown in the video viewer (the <video> src may be a blob: URL)."""
    return page.evaluate("() => (document.getElementById('qlVideoTitle') || {}).textContent || ''").strip()


def fav_state(srv, mid) -> int:
    return db_rows(srv, "SELECT favorite FROM media_items WHERE id = ?", (mid,))[0]["favorite"]


# ── F061: favorite directly from the viewer (photo and video) ────────────────

@pytest.mark.parametrize("kind", ["photo", "video"])
def test_f061_viewer_favorite_toggle(tmp_path: Path, kind) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        mid = upload_photo(api, tmp_path, uid("favp")) if kind == "photo" else upload_video(api, tmp_path, uid("favv"), dur=2.0)
        reload_app(page)
        open_card(page, mid)
        btn = page.locator("#qlPhotoFavBtn" if kind == "photo" else "#qlVideoFavBtn")
        btn.wait_for(state="visible", timeout=5000)
        assert fav_state(srv, mid) == 0
        btn.click()
        wait_until(page, lambda: fav_state(srv, mid) == 1, what=f"F061: {kind} viewer favorite saved")
        btn.click()
        wait_until(page, lambda: fav_state(srv, mid) == 0, what=f"F061: {kind} viewer favorite removed")
        browser.close()


# ── F062: next button and arrow keys move to the next video ──────────────────

def test_f062_video_next_button_and_arrow_keys(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        ids = [upload_video(api, tmp_path, uid(f"nav{i}"), dur=2.0, color=c) for i, c in enumerate(("red", "green", "blue"))]
        reload_app(page)
        items = [m for m in api.media(sort="newest") if m["id"] in ids]
        titles = {m["id"]: m["title"] for m in items}
        order = [m["id"] for m in items]
        assert len(order) == 3
        open_card(page, order[0])
        wait_until(page, lambda: current_title(page) == titles[order[0]], what="viewer shows first video")
        page.locator('[data-testid="ql-video-next"]').click()
        wait_until(page, lambda: current_title(page) == titles[order[1]], what="F062: next button shows library-next video")
        page.keyboard.press("ArrowRight")
        wait_until(page, lambda: current_title(page) == titles[order[2]], what="F062: ArrowRight shows next video")
        page.keyboard.press("ArrowLeft")
        wait_until(page, lambda: current_title(page) == titles[order[1]], what="F062: ArrowLeft shows previous video")
        page.locator('[data-testid="ql-video-prev"]').click()
        wait_until(page, lambda: current_title(page) == titles[order[0]], what="F062: prev button shows previous video")
        browser.close()


# ── F063: the wheel hint matches what the wheel does (zoom) ──────────────────

def test_f063_wheel_hint_matches_zoom_behavior(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        ids = [upload_video(api, tmp_path, uid(f"wheel{i}"), dur=2.0, color=c) for i, c in enumerate(("red", "blue"))]
        reload_app(page)
        hint = page.locator("#qlVideoZoomIn").get_attribute("data-tip") or page.locator("#qlVideoZoomIn").get_attribute("title") or ""
        assert "휠" in hint and "확대" in hint, f"F063: wheel hint {hint!r} does not say the wheel zooms"
        assert "다음" not in hint, f"F063: wheel hint still claims wheel goes to next video: {hint!r}"
        open_card(page, ids[0])
        before_title = current_title(page)
        vb = rect(page, "#qlVideoEl")
        page.mouse.move(vb["x"] + vb["w"] / 2, vb["y"] + vb["h"] / 2)
        page.mouse.wheel(0, -300)
        page.wait_for_function(
            "() => { const r = document.getElementById('qlVideoZoomReset'); return !!r && !r.hidden && r.getClientRects().length > 0 && parseInt(r.textContent, 10) > 100; }",
            timeout=5000)
        assert current_title(page) == before_title, "F063: wheel changed the video instead of zooming"
        page.locator("#qlVideoZoomReset").click()
        page.wait_for_function("() => parseInt(document.getElementById('qlVideoZoomReset').textContent, 10) === 100", timeout=5000)
        browser.close()


# ── D03 / F106: moving to trash offers undo ─────────────────────────────────

def test_d03_f106_trash_move_offers_undo(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        mid = upload_photo(api, tmp_path, uid("trash"))
        keep = upload_photo(api, tmp_path, uid("keep"))
        reload_app(page)

        def trashed(m):
            return db_rows(srv, "SELECT deleted_at FROM media_items WHERE id = ?", (m,))[0]["deleted_at"] is not None

        card = page.locator(f'#mediaGrid [data-media-id="{mid}"]')
        card.wait_for(state="visible", timeout=10000)
        card.click(button="right")
        page.locator("#mediaCardMenu .vp-context-item", has_text="휴지통으로 이동").click()
        page.locator('[data-testid="toast-undo"]').last.wait_for(state="visible", timeout=5000)
        wait_until(page, lambda: trashed(mid), what="item moved to trash")
        click_undo(page)
        wait_until(page, lambda: not trashed(mid), what="D03/F106: undo restores the item from trash")
        assert not trashed(keep)
        browser.close()


# ── D03 / F118: removing from a collection offers undo ──────────────────────

def test_d03_f118_collection_remove_offers_undo(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        mid = upload_photo(api, tmp_path, uid("colin"))
        col = api.post("/api/collections", {"name": uid("coll")})
        cid = col.get("id") or col["collection"]["id"]
        api.post(f"/api/collections/{cid}/items", {"media_id": mid})
        reload_app(page)

        def in_col():
            return bool(db_rows(srv, "SELECT media_id FROM collection_items WHERE collection_id = ? AND media_id = ?", (cid, mid)))

        nav(page, "nav-collections")
        cc = page.locator(f'.col-card[data-collection-id="{cid}"]')
        cc.wait_for(state="visible", timeout=8000)
        cc.click()
        card = page.locator(f'#collectionMediaGrid [data-media-id="{mid}"]').first
        card.wait_for(state="visible", timeout=8000)
        card.click(button="right")
        page.locator("#mediaCardMenu .vp-context-item", has_text="컬렉션에서 빼기").click()
        page.locator('[data-testid="toast-undo"]').last.wait_for(state="visible", timeout=5000)
        wait_until(page, lambda: not in_col(), what="item removed from collection")
        click_undo(page)
        wait_until(page, in_col, what="D03/F118: undo puts the item back into the collection")
        assert mid in api.media_ids(), "media itself must stay in library"
        browser.close()


# ── D09: the app itself does not gzip responses (Cloudflare compresses) ──────

def test_d09_app_does_not_gzip(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page()
        api = login_ui(page, srv.base)
        for i in range(3):
            upload_photo(api, tmp_path, uid(f"gz{i}"))
        for path in ("/api/media", "/", "/static/app.js"):
            r = page.request.get(srv.base + path, headers={"Accept-Encoding": "gzip, br"})
            assert r.ok, (path, r.status)
            enc = r.headers.get("content-encoding", "")
            assert "gzip" not in enc and "br" not in enc, f"D09: {path} was compressed by the app ({enc})"
        browser.close()

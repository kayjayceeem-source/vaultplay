"""v1.6.4 result verification: photo editing, compare-original, minimize/taskbar.

Audit items: F030 F032 F033 F034 F035 F036 F037 F038 K12.
Outcomes are pixels of the preview/thumbnail/saved file and server rows.
"""
from __future__ import annotations

import base64
import io
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from verify119_helpers import (
    _Server, _launch, _make_photo, db_rows, login_ui, uid, wait_until,
)

# Draw the photo <img> into a canvas and return a small RGB grid (w x h samples).
JS_IMG_GRID = """([sel, w, h]) => {
  const img = document.querySelector(sel);
  if (!img || !img.naturalWidth) return null;
  const c = document.createElement('canvas'); c.width = w; c.height = h;
  const g = c.getContext('2d'); g.drawImage(img, 0, 0, w, h);
  const d = g.getImageData(0, 0, w, h).data;
  const out = [];
  for (let i = 0; i < d.length; i += 4) out.push([d[i], d[i+1], d[i+2]]);
  return {grid: out, w: w, h: h, nw: img.naturalWidth, nh: img.naturalHeight, transform: getComputedStyle(img).transform, filter: getComputedStyle(img).filter};
}"""


def img_grid(page, sel="#qlPhotoImg", w=32, h=24):
    page.wait_for_function("s => { const i = document.querySelector(s); return !!i && i.complete && i.naturalWidth > 0; }", arg=sel, timeout=10000)
    return page.evaluate(JS_IMG_GRID, [sel, w, h])


def grid_diff(a, b) -> float:
    ga, gb = a["grid"], b["grid"]
    return sum(abs(x[k] - y[k]) for x, y in zip(ga, gb) for k in range(3)) / (len(ga) * 3)


def open_photo_edit(page, mid):
    card = page.locator(f'#mediaGrid [data-media-id="{mid}"]').first
    card.wait_for(state="visible", timeout=10000)
    card.click()
    page.wait_for_selector("#quickLookOverlay", state="visible", timeout=8000)
    page.locator('[data-testid="ql-photo-edit"]').click()
    page.wait_for_selector("#qlPhotoEditDock", state="visible", timeout=10000)
    page.wait_for_function("() => !!window.VP_EDITORS", timeout=10000)


def upload_photo(api, tmp_path, name, pattern="testsrc2", size="640x480") -> str:
    p = tmp_path / f"{name}.png"
    _make_photo(p, pattern=pattern, size=size)
    return api.upload(p, "image/png")


def thumb_bytes(api, mid) -> bytes:
    r = api.page.request.get(api.base + f"/api/media/{mid}/thumb")
    assert r.ok, r.status
    return r.body()


def png_grid(data: bytes, w=32, h=24):
    from PIL import Image
    im = Image.open(io.BytesIO(data)).convert("RGB").resize((w, h))
    return {"grid": [list(p) for p in im.getdata()]}


def rotate_preview_changed(page, before) -> bool:
    after = img_grid(page)
    return grid_diff(before, after) > 3 or before["transform"] != after["transform"] or (before["nw"], before["nh"]) != (after["nw"], after["nh"])


def test_f030_k12_hold_compare_shows_original_and_keeps_edits(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        mid = upload_photo(api, tmp_path, uid("f030"))
        page.reload()
        open_photo_edit(page, mid)
        original = img_grid(page)
        page.locator('#photoToolRotate').click()
        wait_until(page, lambda: rotate_preview_changed(page, original), what="rotate changes preview")
        edited = img_grid(page)
        btn = page.locator('[data-testid="photo-edit-compare-original"]')
        label = btn.inner_text().strip()
        title = btn.get_attribute("title") or ""
        assert "원본" in label or "원본" in title, f"F030: compare button label {label!r} {title!r}"
        box = btn.bounding_box()
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        page.mouse.down()
        wait_until(page, lambda: grid_diff(img_grid(page), original) < 3 and img_grid(page)["transform"] == original["transform"],
                   what="K12: holding shows the original")
        page.mouse.up()
        wait_until(page, lambda: grid_diff(img_grid(page), edited) < 3 and img_grid(page)["transform"] == edited["transform"],
                   what="F030: release restores the edit")
        undo_disabled = page.locator('[data-testid="photo-edit-undo"]').is_disabled()
        assert not undo_disabled, "F030: edit history lost after compare"
        browser.close()


def test_f032_unsaved_edit_not_shown_in_library_thumbnail(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        mid = upload_photo(api, tmp_path, uid("f032"))
        page.reload()
        before = thumb_bytes(api, mid)
        open_photo_edit(page, mid)
        page.locator('#photoToolRotate').click()
        page.locator('[data-testid="btn-phototoolfliph"]').click()
        # Leave without saving: Esc -> discard if asked.
        page.keyboard.press("Escape")
        if page.locator('#modalLayer [data-testid="confirm-ok"]').is_visible():
            page.locator('#modalLayer [data-testid="confirm-ok"]').click()
        page.keyboard.press("Escape")
        page.wait_for_function("() => document.getElementById('quickLookOverlay').hidden", timeout=8000)
        after = thumb_bytes(api, mid)
        assert after == before, "F032: unsaved edit changed the stored thumbnail"
        assert grid_diff(png_grid(after), png_grid(before)) == 0
        browser.close()


def _taskbar_tiles(page):
    return page.locator('#activityPopover [data-activity-key^="draft:"]')


def _open_activity(page):
    if not page.locator("#activityPopover").is_visible():
        page.locator("#activityBtn").click()
    page.locator("#activityPopover").wait_for(state="visible", timeout=5000)


def test_f033_minimized_edit_close_button_closes_immediately(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        mid = upload_photo(api, tmp_path, uid("f033"))
        page.reload()
        open_photo_edit(page, mid)
        page.locator('#photoToolRotate').click()
        page.locator('[data-testid="btn-photoedmin"]').click()
        _open_activity(page)
        _taskbar_tiles(page).first.wait_for(state="visible", timeout=8000)
        assert _taskbar_tiles(page).count() == 1
        _taskbar_tiles(page).first.locator('[data-testid="activity-edit-close"]').click()
        # "Immediately": the tile is gone and no discard question blocks it... but a dirty
        # draft may legitimately ask. Record whether a confirm appeared.
        page.wait_for_function(
            """() => document.querySelectorAll('#activityPopover [data-activity-key^="draft:"]').length === 0 || (!document.getElementById('modalLayer').hidden)""",
            timeout=5000,
        )
        asked = page.evaluate("() => !document.getElementById('modalLayer').hidden")
        if asked:
            page.locator('#modalLayer [data-testid="confirm-ok"]').click()
        wait_until(page, lambda: _taskbar_tiles(page).count() == 0, what="F033: minimized tile closed")
        assert not asked, "F033: closing a minimized edit asked instead of closing immediately"
        browser.close()


def test_f034_new_save_clears_previous_minimized_draft(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        mid = upload_photo(api, tmp_path, uid("f034"))
        page.reload()
        open_photo_edit(page, mid)
        page.locator('#photoToolRotate').click()
        page.locator('[data-testid="btn-photoedmin"]').click()
        _open_activity(page)
        _taskbar_tiles(page).first.wait_for(state="visible", timeout=8000)
        # Re-open the same photo, edit and save a copy.
        page.locator("#activityBtn").click()
        page.locator("#activityPopover").wait_for(state="hidden", timeout=5000)
        open_photo_edit(page, mid)
        page.locator('[data-testid="btn-phototoolflipv"]').click()
        before_ids = set(api.media_ids())
        page.locator('[data-testid="photo-edit-save"]').click()
        wait_until(page, lambda: len(set(api.media_ids()) - before_ids) == 1, timeout=20, what="F034: copy saved")
        _open_activity(page)
        wait_until(page, lambda: _taskbar_tiles(page).count() == 0, what="F034: old minimized draft cleared after save")
        browser.close()


def test_f035_undo_button_enabled_after_rotate_and_flip(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        mid = upload_photo(api, tmp_path, uid("f035"))
        page.reload()
        open_photo_edit(page, mid)
        undo = page.locator('[data-testid="photo-edit-undo"]')
        assert undo.is_disabled(), "undo should start disabled"
        original = img_grid(page)
        page.locator('#photoToolRotate').click()
        assert not undo.is_disabled(), "F035: undo disabled after rotate"
        rotated = img_grid(page)
        page.locator('[data-testid="btn-phototoolfliph"]').click()
        assert not undo.is_disabled(), "F035: undo disabled after flip"
        undo.click()
        wait_until(page, lambda: grid_diff(img_grid(page), rotated) < 3 and img_grid(page)["transform"] == rotated["transform"],
                   what="F035: undo reverts flip")
        undo.click()
        wait_until(page, lambda: grid_diff(img_grid(page), original) < 3 and img_grid(page)["transform"] == original["transform"],
                   what="F035: undo reverts rotate")
        browser.close()


def _box(page, sel):
    b = page.locator(sel).bounding_box()
    assert b, f"{sel} not visible"
    return b


def test_f036_ctrl_z_undoes_crop_move(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        mid = upload_photo(api, tmp_path, uid("f036"))
        page.reload()
        open_photo_edit(page, mid)
        page.locator("#photoToolCrop").click()
        page.wait_for_selector("#photoCropBox", state="visible", timeout=8000)
        # Shrink the crop first from its bottom-right handle so it can be moved.
        handle = page.locator("#photoCropBox .crop-h.se")
        # bounding_box() can report a stale pre-layout position right after the crop
        # overlay appears; read the live rect instead.
        page.wait_for_function("() => { const e = document.querySelector('#photoCropBox .crop-h.se'); return !!e && e.getBoundingClientRect().x > 100; }")
        hb = page.evaluate("() => { const r = document.querySelector('#photoCropBox .crop-h.se').getBoundingClientRect(); return {x: r.x, y: r.y, width: r.width, height: r.height}; }")
        page.mouse.move(hb["x"] + hb["width"] / 2, hb["y"] + hb["height"] / 2)
        page.mouse.down()
        page.mouse.move(hb["x"] - 120, hb["y"] - 90, steps=8)
        page.mouse.up()
        wait_until(page, lambda: _box(page, "#photoCropBox")["width"] < 600, what="crop shrunk before move")
        start = _box(page, "#photoCropBox")
        cx, cy = start["x"] + start["width"] / 2, start["y"] + start["height"] / 2
        page.mouse.move(cx, cy)
        page.mouse.down()
        page.mouse.move(cx + 60, cy + 40, steps=8)
        page.mouse.up()
        moved = _box(page, "#photoCropBox")
        assert abs(moved["x"] - start["x"]) > 20 or abs(moved["y"] - start["y"]) > 20, f"crop did not move: {start} -> {moved}"
        page.keyboard.press("Control+z")
        wait_until(page, lambda: abs(_box(page, "#photoCropBox")["x"] - start["x"]) < 3 and abs(_box(page, "#photoCropBox")["y"] - start["y"]) < 3,
                   what=f"F036: Ctrl+Z restores crop position {start}, moved {moved}")
        browser.close()


def _save_copy_and_fetch(page, api, srv, before_ids, out: Path) -> Path:
    from verify119_helpers import _decrypt_media
    page.locator('[data-testid="photo-edit-save"]').click()
    new = wait_until(page, lambda: list(set(api.media_ids()) - before_ids), timeout=20, what="edited copy saved")
    owner = db_rows(srv, "SELECT owner_id FROM media_items WHERE id = ?", (new[0],))[0]["owner_id"]
    return _decrypt_media(srv, owner, new[0], out)


def _sharpness(img, box) -> float:
    """Variance of a Laplacian-like gradient in a fractional box (x0, y0, x1, y1)."""
    import numpy as np
    g = np.asarray(img.convert("L"), dtype=float)
    h, w = g.shape
    x0, y0, x1, y1 = box
    sub = g[int(y0 * h):int(y1 * h), int(x0 * w):int(x1 * w)]
    return float(np.var(np.diff(sub, axis=0)) + np.var(np.diff(sub, axis=1)))


def _draw_rect_blur(page):
    page.locator("#photoToolBlur").click()
    page.wait_for_selector("#photoBlurPopup", state="visible", timeout=8000)
    page.locator('[data-blur-mode="rect"]').click()
    img = _box(page, "#qlPhotoImg")
    x0 = img["x"] + img["width"] * 0.55
    y0 = img["y"] + img["height"] * 0.55
    x1 = img["x"] + img["width"] * 0.90
    y1 = img["y"] + img["height"] * 0.90
    page.mouse.move(x0, y0)
    page.mouse.down()
    down = _box(page, "#qlPhotoImg")
    page.mouse.move(x1, y1, steps=10)
    page.mouse.up()
    assert all(abs(down[k] - img[k]) < 1 for k in ("x", "y", "width", "height")), \
        f"photo moved when blur drawing started: before {img}, during {down}"


def test_f037_rect_blur_only_blurs_dragged_rectangle(tmp_path: Path) -> None:
    from PIL import Image
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        uid_name_f037 = uid("f037")
        mid = upload_photo(api, tmp_path, uid_name_f037)
        page.reload()
        open_photo_edit(page, mid)
        _draw_rect_blur(page)
        if not page.locator("#photoBlurPopup").is_visible():
            page.locator("#photoToolBlur").click()
        page.wait_for_selector("#photoBlurPopup", state="visible", timeout=5000)
        out = _save_copy_and_fetch(page, api, srv, set(api.media_ids()), tmp_path / "f037_out.png")
        src_path = tmp_path / f"{uid_name_f037}.png"
        src = Image.open(src_path)
        res = Image.open(out)
        inside = (0.62, 0.62, 0.84, 0.84)
        outside_tl = (0.05, 0.05, 0.40, 0.40)
        outside_tr = (0.55, 0.05, 0.95, 0.40)
        r_in = _sharpness(res, inside) / max(1e-6, _sharpness(src, inside))
        r_tl = _sharpness(res, outside_tl) / max(1e-6, _sharpness(src, outside_tl))
        r_tr = _sharpness(res, outside_tr) / max(1e-6, _sharpness(src, outside_tr))
        assert r_in < 0.6, f"F037: dragged rectangle not blurred (sharpness ratio {r_in:.2f})"
        assert r_tl > 0.85 and r_tr > 0.85, f"F037: area outside rectangle blurred (ratios {r_tl:.2f}, {r_tr:.2f})"
        browser.close()


def test_f038_blur_panel_undo_removes_last_blur(tmp_path: Path) -> None:
    from PIL import Image
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        uid_name_f038 = uid("f038")
        mid = upload_photo(api, tmp_path, uid_name_f038)
        page.reload()
        open_photo_edit(page, mid)
        _draw_rect_blur(page)
        if not page.locator("#photoBlurPopup").is_visible():
            page.locator("#photoToolBlur").click()
        page.locator('#photoBlurUndoBtn').click()
        page.wait_for_selector("#photoBlurPopup", state="visible", timeout=5000)
        out = _save_copy_and_fetch(page, api, srv, set(api.media_ids()), tmp_path / "f038_out.png")
        src = Image.open(tmp_path / f"{uid_name_f038}.png")
        res = Image.open(out)
        inside = (0.62, 0.62, 0.84, 0.84)
        ratio = _sharpness(res, inside) / max(1e-6, _sharpness(src, inside))
        assert ratio > 0.85, f"F038: blur still present after blur-panel undo (sharpness ratio {ratio:.2f})"
        assert res.size == src.size
        browser.close()

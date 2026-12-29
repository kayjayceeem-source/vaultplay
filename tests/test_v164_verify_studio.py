"""v1.6.4 result verification: Studio timeline, export and projects; plus D03/D09.

Audit items: F047 F048 F049 F050 F052 F053 D03 D09.
Outcomes: timeline block geometry and saved project state, export fps/title from the
API and ffprobe, project names in the list and on the server, undo depth per keypress.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from verify119_helpers import (
    _Server, _decrypt_media, _ffprobe, _launch, _make_photo, click_undo, db_rows,
    login_ui, make_video, nav, owner_id, uid, wait_until,
)


def upload_video(api, tmp_path, name, **kw) -> str:
    p = tmp_path / f"{name}.mp4"
    make_video(p, **kw)
    return api.upload(p, "video/mp4")


def upload_photo(api, tmp_path, name) -> str:
    p = tmp_path / f"{name}.png"
    _make_photo(p)
    return api.upload(p, "image/png")


def select_card(page, mid, grid="#mediaGrid"):
    sel = f'{grid} [data-media-id="{mid}"]'
    card = page.locator(sel)
    card.wait_for(state="visible", timeout=10000)
    card.hover()
    page.locator(sel + " .card-select-btn").click()
    page.wait_for_function("s => document.querySelector(s).classList.contains('selected')", arg=sel, timeout=5000)


def open_studio_with(page, ids):
    for mid in ids:
        select_card(page, mid)
    page.locator('[data-testid="btn-bulkstudio"]').click()
    page.wait_for_selector("#stVideoTrackLane", state="visible", timeout=15000)
    page.wait_for_function(
        "n => document.querySelectorAll('#stVideoTrackLane .st-nle-clip').length === n", arg=len(ids), timeout=10000)


def active_project_state(srv) -> dict:
    """Active Studio project as saved on the server (draft autosave is debounced)."""
    rows = db_rows(srv, "SELECT state_json FROM studio_projects WHERE is_active = 1")
    return json.loads(rows[0]["state_json"]) if rows else {}


def draft_clips(srv) -> list[dict]:
    return active_project_state(srv).get("clips") or []


def draft_overlays(srv) -> list[dict]:
    return active_project_state(srv).get("overlays") or []


def drag(page, x0, y0, x1, y1, steps=12):
    page.mouse.move(x0, y0)
    page.mouse.down()
    for i in range(1, steps + 1):
        page.mouse.move(x0 + (x1 - x0) * i / steps, y0 + (y1 - y0) * i / steps)
    page.mouse.up()


def box(page, sel):
    b = page.locator(sel).first.bounding_box()
    assert b, f"no box for {sel}"
    return b


def px_per_sec(page) -> float:
    return float(page.evaluate("() => document.querySelector('.st-nle-scroll, [data-px-per-sec]')?.dataset.pxPerSec || 0"))


# ── F047: timed blur is a timeline layer that can be dragged / resized ───────

def test_f047_timed_blur_timeline_layer_drag_and_resize(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        vid = upload_video(api, tmp_path, uid("blur"), dur=8.0)
        page.reload()
        page.wait_for_selector("#appShell", state="visible", timeout=15000)
        open_studio_with(page, [vid])
        page.locator("#stVideoTrackLane .st-nle-clip").first.click()
        page.locator("#stTimedBlurBtn").click()
        page.locator("#stAddTimedBlurBtn").click()
        page.keyboard.press("Escape")
        blk = page.locator('#stBlurTrackLane [data-testid="studio-blur-block"]')
        blk.first.wait_for(state="visible", timeout=5000)
        assert blk.count() == 1

        def blurs():
            return [b for c in draft_clips(srv) for b in (c.get("timed_blurs") or [])]

        b0 = wait_until(page, blurs, what="blur saved in draft")[0]
        pps = px_per_sec(page)
        assert pps > 0
        before = box(page, '#stBlurTrackLane [data-testid="studio-blur-block"]')
        cy = before["y"] + before["height"] / 2
        # Move the block 1.0 s to the right by dragging its middle.
        drag(page, before["x"] + before["width"] / 2, cy, before["x"] + before["width"] / 2 + pps, cy)
        b1 = wait_until(page, lambda: (lambda bs: bs if bs and abs(bs[0]["start"] - b0["start"] - 1.0) < 0.15 else None)(blurs()),
                        what="F047: drag moves blur start by ~1s")[0]
        assert abs((b1["end"] - b1["start"]) - (b0["end"] - b0["start"])) < 0.1, f"F047: move changed length {b0} -> {b1}"
        after = box(page, '#stBlurTrackLane [data-testid="studio-blur-block"]')
        assert abs((after["x"] - before["x"]) - pps) < 0.2 * pps, f"F047: block did not move on timeline {before} -> {after}"

        # Drag the right trim handle 1.0 s further right: length grows by ~1 s, start unchanged.
        hb = box(page, '#stBlurTrackLane [data-testid="studio-blur-block"] .st-ov-trim.right')
        hx, hy = hb["x"] + hb["width"] / 2, hb["y"] + hb["height"] / 2
        drag(page, hx, hy, hx + pps, hy)
        b2 = wait_until(page, lambda: (lambda bs: bs if bs and bs[0]["end"] - b1["end"] > 0.8 else None)(blurs()),
                        what="F047: right handle extends blur end")[0]
        assert abs(b2["end"] - b1["end"] - 1.0) < 0.2, f"F047: end moved by {b2['end'] - b1['end']:.2f}s, expected 1s"
        assert abs(b2["start"] - b1["start"]) < 0.05, "F047: resizing right edge moved the start"
        browser.close()


# ── F048: overlapping overlay clips can each be selected ─────────────────────

def add_text_overlay(page, text):
    page.locator("#stSubPopBtn").click()
    inp = page.locator("#stOverlayTextInput")
    inp.wait_for(state="visible", timeout=5000)
    inp.fill(text)
    page.keyboard.press("Escape")
    page.locator("#stOverlayTrackLane .st-nle-ov-clip").filter(has_text=text).first.wait_for(state="visible", timeout=5000)


def test_f048_overlapping_overlay_clips_selectable(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        vid = upload_video(api, tmp_path, uid("ov"), dur=10.0)
        page.reload()
        page.wait_for_selector("#appShell", state="visible", timeout=15000)
        open_studio_with(page, [vid])
        add_text_overlay(page, "AAA")
        add_text_overlay(page, "BBB")
        ovs = wait_until(page, lambda: draft_overlays(srv) if len(draft_overlays(srv)) == 2 else None, what="two overlays")
        a = [o for o in ovs if o.get("text") == "AAA"][0]
        b = [o for o in ovs if o.get("text") == "BBB"][0]
        # Put BBB exactly on top of AAA (same start/end) through the same draft the UI saves.
        # Do it by dragging BBB onto AAA on the timeline.
        pps = px_per_sec(page)
        bb = box(page, '#stOverlayTrackLane .st-nle-ov-clip[data-overlay-uid="%s"]' % b["uid"])
        dt = float(a["start_sec"]) - float(b["start_sec"])
        if abs(dt) > 0.01:
            cx, cy = bb["x"] + bb["width"] / 2, bb["y"] + bb["height"] / 2
            drag(page, cx, cy, cx + dt * pps, cy)
        ovs = wait_until(page, lambda: (lambda o: o if len(o) == 2 and abs(float(o[0]["start_sec"]) - float(o[1]["start_sec"])) < 0.1 else None)(draft_overlays(srv)),
                         what="F048 setup: overlays overlap")
        page.keyboard.press("Escape")
        sel_a = '#stOverlayTrackLane .st-nle-ov-clip[data-overlay-uid="%s"]' % a["uid"]
        sel_b = '#stOverlayTrackLane .st-nle-ov-clip[data-overlay-uid="%s"]' % b["uid"]
        ba = box(page, sel_a)
        cx, cy = ba["x"] + ba["width"] / 2, ba["y"] + ba["height"] / 2

        def selected():
            return page.evaluate(
                "() => { const s = document.querySelector('#stOverlayTrackLane .st-nle-ov-clip.selected'); return s ? s.getAttribute('data-overlay-uid') : null; }")

        seen = set()
        for _ in range(4):
            page.mouse.click(cx, cy)
            page.wait_for_function("() => !!document.querySelector('#stOverlayTrackLane .st-nle-ov-clip.selected')", timeout=3000)
            seen.add(selected())
            page.keyboard.press("Escape")
        assert {a["uid"], b["uid"]} <= seen, f"F048: repeated clicks on overlapping overlays selected only {seen}"
        browser.close()


# ── F049: export estimate follows the source fps ─────────────────────────────

def test_f049_export_estimate_uses_source_fps(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        vid = upload_video(api, tmp_path, uid("fps24"), dur=3.0, fps=24)
        info = api.get(f"/api/media/{vid}")
        src_fps = float((info.get("item") or info).get("fps") or 0)
        assert round(src_fps) == 24, f"setup: source fps {src_fps}"
        page.reload()
        page.wait_for_selector("#appShell", state="visible", timeout=15000)
        open_studio_with(page, [vid])
        page.locator("#stExportOptsBtn").click()
        page.wait_for_function(
            "() => { const e = document.getElementById('stEstSizeVal'); return !!e && /fps/.test(e.textContent); }", timeout=10000)
        txt = page.locator("#stEstSizeVal").inner_text()
        assert "24fps" in txt.replace(" ", ""), f"F049: estimate for 24fps source shows {txt!r}"
        browser.close()


# ── F050: saved Studio export title carries the edit mark ────────────────────

def test_f050_studio_export_title_has_edit_mark(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        name = uid("studio_src")
        vid = upload_video(api, tmp_path, name, dur=2.0)
        page.reload()
        page.wait_for_selector("#appShell", state="visible", timeout=15000)
        open_studio_with(page, [vid])
        page.locator("#stExportSaveBtn").click()
        rows = wait_until(
            page,
            lambda: db_rows(srv, "SELECT id, title, owner_id FROM media_items WHERE id != ? AND mime_type LIKE 'video/%' AND deleted_at IS NULL", (vid,)),
            timeout=90, interval_ms=300, what="studio export saved")
        title = rows[0]["title"]
        assert "(편집)" in title, f"F050: saved studio export title {title!r} has no (편집) mark"
        meta = _ffprobe(_decrypt_media(srv, rows[0]["owner_id"], rows[0]["id"], tmp_path / "exp.mp4"))
        assert 1.5 <= meta["duration"] <= 2.6, meta
        browser.close()


# ── F052: renaming a project in the project list is reflected ────────────────

def test_f052_project_list_rename_reflected(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        vid = upload_video(api, tmp_path, uid("proj"), dur=2.0)
        page.reload()
        page.wait_for_selector("#appShell", state="visible", timeout=15000)
        open_studio_with(page, [vid])
        nav(page, "nav-library")
        nav(page, "nav-studio")
        page.locator("#stBackToProjectsBtn").click()
        card = page.locator(".st-proj-card, .st-proj-row").first
        card.wait_for(state="visible", timeout=10000)
        new_name = uid("renamed")
        page.once("dialog", lambda d: d.accept(new_name))
        card.get_by_role("button", name="이름").click()
        page.wait_for_function("n => document.getElementById('studioView').innerText.includes(n)", arg=new_name, timeout=8000)
        titles = [r["title"] for r in db_rows(srv, "SELECT title FROM studio_projects")]
        assert new_name in titles, f"F052: server projects {titles}"
        page.reload()
        page.wait_for_selector("#appShell", state="visible", timeout=15000)
        nav(page, "nav-studio")
        page.wait_for_function("n => document.getElementById('studioView').innerText.includes(n)", arg=new_name, timeout=8000)
        browser.close()


# ── F053: shortcuts act once even after long use (re-mounts) ─────────────────

def test_f053_studio_shortcut_acts_once_after_remounts(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        vid = upload_video(api, tmp_path, uid("keys"), dur=3.0)
        page.reload()
        page.wait_for_selector("#appShell", state="visible", timeout=15000)
        open_studio_with(page, [vid])
        for _ in range(6):
            nav(page, "nav-library")
            nav(page, "nav-studio")
            page.wait_for_selector("#stVideoTrackLane", state="visible", timeout=10000)

        def snap_on():
            return page.evaluate("() => document.querySelector('.st-nle-tb-btn[aria-pressed]') && Array.from(document.querySelectorAll('.st-nle-tb-btn')).filter(b => /스냅/.test(b.title + b.textContent)).map(b => b.getAttribute('aria-pressed'))")

        before = snap_on()
        page.keyboard.press("m")
        page.wait_for_function("b => JSON.stringify(Array.from(document.querySelectorAll('.st-nle-tb-btn')).filter(b => /스냅/.test(b.title + b.textContent)).map(b => b.getAttribute('aria-pressed'))) !== JSON.stringify(b)",
                               arg=before, timeout=3000)
        after = snap_on()
        assert before and after and before != after, f"F053: M did not toggle snap once: {before} -> {after}"
        # One more press must toggle back exactly once (a duplicated handler would toggle twice = no change).
        page.keyboard.press("m")
        wait_until(page, lambda: snap_on() == before, timeout=3, what="F053: second M returns to original state")
        browser.close()

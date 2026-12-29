"""v1.6.4 result verification: Shorts eligibility, info panel state, context menu, no repeats.

Audit items: F064 F066 F067 F068.
Outcomes: which videos Shorts actually plays (by title), info button/drawer state after
moving to the next video, the app context menu on a vertical Short.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from verify119_helpers import _Server, _launch, login_ui, make_video, nav, uid, wait_until

pytestmark = pytest.mark.ui_v164


def active_short(page) -> str:
    return page.evaluate(
        """() => { const a = document.querySelector('#shortsStage video.active') || document.getElementById('shortsVideoA');
                   return (document.getElementById('shortsVideoTitle') || {}).textContent || ''; }""").strip()


def open_shorts(page):
    nav(page, "nav-shorts")
    page.wait_for_selector("#shortsView", state="visible", timeout=8000)
    page.wait_for_function(
        "() => { const t = document.getElementById('shortsVideoTitle'); const e = document.getElementById('shortsEmpty'); "
                 "return (t && t.textContent.trim()) || (e && !e.hidden); }", timeout=10000)


def step_shorts(page, direction=1) -> str:
    before = active_short(page)
    page.locator('[data-testid="shorts-next"]' if direction > 0 else '[data-testid="shorts-prev"]').click()
    page.wait_for_function("b => { const t = (document.getElementById('shortsVideoTitle') || {}).textContent || ''; return t.trim() && t.trim() !== b; }",
                           arg=before, timeout=5000)
    return active_short(page)


def test_f064_shorts_only_portrait_short_videos(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        specs = {
            "portrait_ok": dict(dur=3.0, size="540x960"),
            "portrait2_ok": dict(dur=4.0, size="720x1280"),
            "landscape": dict(dur=3.0, size="960x540"),
            "square": dict(dur=3.0, size="600x600"),
            "toolong": dict(dur=92.0, size="270x480"),
        }
        names = {}
        for key, kw in specs.items():
            name = uid(key)
            f = tmp_path / f"{name}.mp4"
            make_video(f, **kw)
            api.upload(f, "video/mp4")
            names[key] = name
        page.reload()
        page.wait_for_selector("#appShell", state="visible", timeout=15000)
        open_shorts(page)
        seen = {active_short(page)}
        for _ in range(7):
            seen.add(step_shorts(page, 1))
        seen = {s for s in seen if s}
        allowed = {names["portrait_ok"], names["portrait2_ok"]}
        print("F064 seen", seen)
        assert seen <= allowed, f"F064: Shorts played ineligible videos: {seen - allowed}"
        assert seen == allowed, f"F064: eligible Shorts missing: {allowed - seen}"
        assert page.locator('[data-testid="nav-shorts"]').count() == 1
        browser.close()


def test_f068_shorts_do_not_repeat_within_a_cycle(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        n = 6
        names = set()
        for i in range(n):
            name = uid(f"cyc{i}")
            f = tmp_path / f"{name}.mp4"
            make_video(f, dur=2.0 + i * 0.2, size="540x960")
            api.upload(f, "video/mp4")
            names.add(name)
        page.reload()
        page.wait_for_selector("#appShell", state="visible", timeout=15000)
        open_shorts(page)
        seq = [active_short(page)]
        for _ in range(3 * n - 1):
            seq.append(step_shorts(page, 1))
        print("F068", seq)
        for c in range(3):
            cycle = seq[c * n:(c + 1) * n]
            assert set(cycle) == names and len(cycle) == n, f"F068: cycle {c} repeated or skipped videos: {cycle}"
        browser.close()


def test_f067_context_menu_on_vertical_short(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        name = uid("ctx")
        f = tmp_path / f"{name}.mp4"
        make_video(f, dur=3.0, size="540x960")
        api.upload(f, "video/mp4")
        page.reload()
        page.wait_for_selector("#appShell", state="visible", timeout=15000)
        open_shorts(page)
        stage = page.locator("#shortsStage")
        b = stage.bounding_box()
        page.mouse.click(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2, button="right")
        menu = page.locator("#mediaCardMenu")
        menu.wait_for(state="visible", timeout=5000)
        items = menu.locator(".vp-context-item").all_inner_texts()
        print("F067 menu", items)
        assert any("정보" in t for t in items) and any("컬렉션" in t for t in items), f"F067: menu items {items}"
        browser.close()


def test_f066_info_panel_state_after_next_video(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        for i, c in enumerate(("red", "blue")):
            f = tmp_path / f"{uid(f'info{i}')}.mp4"
            make_video(f, dur=2.0, color=c)
            api.upload(f, "video/mp4")
        page.reload()
        page.wait_for_selector("#appShell", state="visible", timeout=15000)
        page.locator("#mediaGrid [data-media-id]").first.click()
        page.wait_for_selector("#quickLookOverlay", state="visible", timeout=8000)
        info_btn = page.locator("#qlVideoInfoBtn")
        info_btn.click()
        page.wait_for_selector("#qlInfoDrawer", state="visible", timeout=5000)
        before = page.locator("#qlVideoTitle").inner_text().strip()
        page.keyboard.press("ArrowRight")
        page.wait_for_function("b => document.getElementById('qlVideoTitle').textContent.trim() !== b", arg=before, timeout=5000)
        page.wait_for_function("() => { const v = document.getElementById('qlVideoEl'); return v && v.readyState >= 1; }", timeout=8000)
        state = page.evaluate(
            """() => { const d = document.getElementById('qlInfoDrawer'); const b = document.getElementById('qlVideoInfoBtn');
                 const open = !!d && !d.hidden && d.getClientRects().length > 0;
                 return {open: open, active: b.classList.contains('active'), pressed: b.getAttribute('aria-pressed')}; }""")
        print("F066", state)
        assert state["open"] == state["active"], f"F066: info drawer open={state['open']} but info button active={state['active']}"
        browser.close()

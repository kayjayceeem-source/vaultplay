"""v1.6.3.1: the next account sees its own grid, viewer and Shorts without reloading."""
from __future__ import annotations

import io
import subprocess
from pathlib import Path

import pytest

from app.auth import create_user
from test_v161_d_behavior_extra import _Server, _launch
from test_v163_account_switch import _login_ui

ACCOUNTS = {
    "A": ("tester", "Password123!"),
    "B": ("userb", "PasswordB123!"),
}


def _seed(p, srv, tmp_path: Path, who: str) -> dict:
    ctx = p.request.new_context()
    try:
        username, password = ACCOUNTS[who]
        login = ctx.post(srv.base + "/api/auth/login", data={"username": username, "password": password})
        assert login.ok, login.text()
        headers = {"X-CSRF-Token": login.json()["csrf_token"]}
        ids = {"photos": [], "videos": []}
        from PIL import Image

        for i in range(4):
            buf = io.BytesIO()
            color = (180, 30 + i * 10, 30) if who == "A" else (30, 80, 160 + i * 10)
            Image.new("RGB", (320, 240), color).save(buf, format="PNG")
            res = ctx.post(
                srv.base + "/api/media/upload",
                headers=headers,
                multipart={"file": {"name": f"photo_{who}_{i}.png", "mimeType": "image/png", "buffer": buf.getvalue()}},
            )
            assert res.status in (200, 201), res.text()
            ids["photos"].append(str(res.json()["item"]["id"]))

        video = tmp_path / f"short_{who}.mp4"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
             f"color=c={'red' if who == 'A' else 'blue'}:size=240x400:rate=24:duration=3",
             "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast", str(video)],
            check=True,
        )
        for i in range(2):
            res = ctx.post(
                srv.base + "/api/media/upload",
                headers=headers,
                multipart={"file": {"name": f"short_{who}_{i}.mp4", "mimeType": "video/mp4", "buffer": video.read_bytes()}},
            )
            assert res.status in (200, 201), res.text()
            ids["videos"].append(str(res.json()["item"]["id"]))
        ids["all"] = ids["photos"] + ids["videos"]
        return ids
    finally:
        ctx.dispose()


def _navigate(page, target: str) -> None:
    selector = "#logoutBtn" if target == "logout" else f'.nav-item[data-view="{target}"]'
    phone = page.evaluate("innerWidth <= 860")
    if phone:
        # Use the drawer's state: its closing animation can leave it briefly on screen.
        page.wait_for_function(
            """() => document.getAnimations().every(a =>
                 !a.effect || !a.effect.target || !a.effect.target.matches('.sidebar')
                 || a.playState !== 'running')"""
        )
        if not page.evaluate("document.getElementById('appShell').classList.contains('mobile-sidebar-open')"):
            page.click("#mobileMenuBtn")
        page.wait_for_function(
            """() => document.getAnimations().every(a =>
                 !a.effect || !a.effect.target || !a.effect.target.matches('.sidebar')
                 || a.playState !== 'running')"""
        )
    page.locator(selector).click(timeout=5000)
    if phone and target != "logout":
        page.wait_for_function(
            "!document.getElementById('appShell').classList.contains('mobile-sidebar-open')"
        )


def _wait_grid(page, ids: dict) -> None:
    page.wait_for_function(
        """ids => [...document.querySelectorAll('#mediaGrid [data-media-id]')].filter(c => {
             const img=c.querySelector('img');
             if (!img || !ids.includes(c.dataset.mediaId) || img.naturalWidth<=0) return false;
             const r=img.getBoundingClientRect();
             return r.width>0 && r.height>0;
           }).length >= 3""",
        arg=ids["all"],
        timeout=3000,
    )


def _assert_private(page, previous: dict) -> None:
    leaked = page.evaluate(
        """ids => {
          const html=document.documentElement.outerHTML;
          return ids.filter(id => html.includes(id));
        }""",
        previous["all"],
    )
    assert leaked == [], f"previous account media remains: {leaked}"


def _open_and_close(page, candidates: list[str], kind: str) -> None:
    # Filter the library so the requested media type is at the top, including on phones.
    filter_kind = "photo" if kind == "photo" else "video"
    page.locator(f'.chip[data-filter-kind="{filter_kind}"]').click(timeout=5000)
    page.wait_for_function(
        """ids => {
          const cards=[...document.querySelectorAll('#mediaGrid [data-media-id]')];
          return cards.length>0 && cards.every(c=>ids.includes(c.dataset.mediaId));
        }""",
        arg=candidates,
        timeout=3000,
    )
    ordered = page.locator("#mediaGrid [data-media-id]").evaluate_all(
        "(els) => els.map(e => e.dataset.mediaId)"
    )
    media_id = next(id for id in ordered if id in candidates)
    # Playwright selects a clickable point inside the thumbnail wrapper.
    wrap = page.locator(f'#mediaGrid [data-media-id="{media_id}"] .media-thumb-wrap')
    wrap.scroll_into_view_if_needed()
    wrap.click(timeout=5000)
    if kind == "photo":
        page.wait_for_function(
            """id => {
              const e=document.getElementById('qlPhotoImg');
              if (!e) return false;
              const r=e.getBoundingClientRect();
              return e.naturalWidth>0 && r.width>0 && r.height>0 && (e.getAttribute('src')||'').includes(id);
            }""",
            arg=media_id,
            timeout=3000,
        )
    else:
        page.wait_for_function(
            """id => {
              const e=document.getElementById('qlVideoEl');
              if (!e) return false;
              const r=e.getBoundingClientRect();
              return e.readyState>=2 && e.videoWidth>0 && r.width>0 && r.height>0
                && (document.getElementById('qlVideoDownload').getAttribute('href')||'').includes(id);
            }""",
            arg=media_id,
            timeout=3000,
        )
    page.keyboard.press("Escape")
    page.wait_for_selector("#quickLookOverlay", state="hidden", timeout=3000)
    page.locator('.chip[data-filter-kind="all"]').click(timeout=5000)
    page.wait_for_selector("#mediaGrid [data-media-id]", state="visible", timeout=3000)


def _open_shorts(page, ids: dict) -> None:
    _navigate(page, "shorts")
    page.wait_for_function(
        """ids => [...document.querySelectorAll('#shortsView video.active')].some(v => {
             const r=v.getBoundingClientRect();
             return ids.includes(v.dataset.mediaId) && v.readyState>=2 && v.videoWidth>0
               && r.width>0 && r.height>0;
           })""",
        arg=ids["videos"],
        timeout=3000,
    )


@pytest.mark.parametrize("viewport", ["desktop", "phone"])
def test_next_account_renders_library_viewer_and_shorts_without_reload(tmp_path: Path, viewport: str):
    from playwright.sync_api import sync_playwright

    with _Server(tmp_path) as srv, sync_playwright() as p:
        create_user(srv.app.state.settings.db_path, "userb", "PasswordB123!")
        ids = {who: _seed(p, srv, tmp_path, who) for who in ("A", "B")}
        browser = _launch(p)
        try:
            if viewport == "phone":
                ctx = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
            else:
                ctx = browser.new_context(viewport={"width": 1440, "height": 900})
            page = ctx.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(srv.base)
            page.wait_for_selector("#loginUsername", state="visible")
            _login_ui(page, *ACCOUNTS["A"])
            _wait_grid(page, ids["A"])

            navigations: list[str] = []
            page.on(
                "request",
                lambda req: navigations.append(req.url)
                if req.is_navigation_request() and req.frame == page.main_frame else None,
            )

            for previous, current in (("A", "B"), ("B", "A")):
                _open_and_close(page, ids[previous]["photos"], "photo")
                _open_and_close(page, ids[previous]["videos"], "video")
                _open_shorts(page, ids[previous])
                if previous == "B":
                    # Also cover logging out from People.
                    _navigate(page, "people")
                    page.wait_for_selector("#peopleView", state="visible")

                _navigate(page, "logout")
                page.wait_for_selector("#loginUsername", state="visible")
                _assert_private(page, ids[previous])
                html = page.evaluate("document.documentElement.outerHTML")
                assert f"photo_{previous}_" not in html
                assert f"short_{previous}_" not in html
                page.wait_for_function(
                    """() => [...document.querySelectorAll("video")].every(v =>
                         v.paused && v.buffered.length === 0)"""
                )
                logout_title = page.locator("#shortsVideoTitle").text_content()
                assert page.evaluate(
                    """() => [...document.querySelectorAll(
                         '#qlPhotoImg, #qlVideoEl, #shortsView video')].every(e =>
                         !e.getAttribute('src') && !e.getAttribute('poster'))"""
                )

                page.fill("#loginUsername", ACCOUNTS[current][0])
                page.fill("#loginPassword", ACCOUNTS[current][1])
                page.click("#loginForm button[type=submit]")
                _wait_grid(page, ids[current])
                _assert_private(page, ids[previous])
                cards = page.locator("#mediaGrid [data-media-id]").evaluate_all(
                    "(els) => els.map(e => e.dataset.mediaId)"
                )
                assert sorted(cards) == sorted(set(ids[current]["all"]))

                _open_and_close(page, ids[current]["photos"], "photo")
                _open_and_close(page, ids[current]["videos"], "video")
                _open_shorts(page, ids[current])
                _assert_private(page, ids[previous])
                _navigate(page, "library")
                _wait_grid(page, ids[current])
                assert logout_title == ""

            assert navigations == [], f"account switching reloaded the page: {navigations}"
            assert errors == [], errors
        finally:
            browser.close()

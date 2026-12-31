"""v1.6.3 privacy: after logout, another account must never see the previous account's thumbnails.

Kaycee reported (2026-12-29): log out, log in as someone else, and the previous account's
thumbnails are visible. Cause under test: logout hid the app shell but left the previous
user's cards (with decoded <img> thumbnails) in the DOM, so the next login painted them
until the new user's list response arrived.
"""
from __future__ import annotations

import io
import subprocess
from pathlib import Path

from test_v161_d_behavior_extra import _Server, _launch, _make_normal_video
from app.auth import create_user

VISIBLE_CARDS = """(() => [...document.querySelectorAll('[data-media-id]')]
  .filter(c => { const r = c.getBoundingClientRect(); return r.width > 0 && r.height > 0; })
  .map(c => c.dataset.mediaId))()"""

ALL_MEDIA_NODES = """(() => document.querySelectorAll(
  '#mediaGrid [data-media-id], #collectionMediaGrid [data-media-id], #trashGrid [data-media-id],' +
  ' #librarySimilarGrid [data-media-id], img[src*="/thumb"], img[src*="/thumbnail"],' +
  ' video[src*="/api/media"], source[src*="/api/media"]').length)()"""


def _make_bars_video(path: Path) -> None:
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "smptebars=size=640x360:rate=24:duration=2",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)],
        check=True,
    )


def _login_ui(page, username: str, password: str) -> None:
    page.fill("#loginUsername", username)
    page.fill("#loginPassword", password)
    page.click("#loginForm button[type=submit]")
    page.wait_for_selector("#appShell", state="visible")


def _logout_ui(page) -> None:
    page.click("#logoutBtn")
    page.wait_for_selector("#loginUsername", state="visible")


def _upload_ui_session(page, base: str, path: Path) -> str:
    csrf = page.evaluate("fetch('/api/auth/me').then(r => r.json()).then(j => j.csrf_token)")
    up = page.request.post(
        base + "/api/media/upload",
        headers={"X-CSRF-Token": csrf},
        multipart={"file": {"name": path.name, "mimeType": "video/mp4", "buffer": path.read_bytes()}},
    )
    assert up.status in (200, 201), up.text()
    return up.json()["item"]["id"]


def _setup_two_users(srv, tmp_path: Path) -> tuple[Path, Path]:
    create_user(srv.app.state.settings.db_path, "userb", "PasswordB123!")
    va, vb = tmp_path / "acct_a.mp4", tmp_path / "acct_b.mp4"
    _make_normal_video(va, dur=2.0)
    _make_bars_video(vb)
    return va, vb


MEDIA_ATTRS_FOR = """ids => {
  const found = [];
  document.querySelectorAll('[src], [href], [poster]').forEach(el => {
    ['src', 'href', 'poster'].forEach(attr => {
      const value = el.getAttribute(attr);
      if (value && ids.some(id => value.includes(id))) {
        found.push({tag: el.tagName, id: el.id, attr: attr, value: value});
      }
    });
  });
  return found;
}"""


def test_logout_then_other_account_login_never_shows_previous_thumbnails(tmp_path: Path):
    from playwright.sync_api import sync_playwright

    with _Server(tmp_path) as srv, sync_playwright() as p:
        va, vb = _setup_two_users(srv, tmp_path)
        browser = _launch(p)
        ctx = browser.new_context(viewport={"width": 1400, "height": 900})
        page = ctx.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        thumb_responses: list[tuple[str, int]] = []
        page.on("response", lambda r: thumb_responses.append((r.url, r.status)) if "/thumb" in r.url else None)

        page.goto(srv.base)
        page.wait_for_selector("#loginUsername", state="visible")
        _login_ui(page, "userb", "PasswordB123!")
        bid = _upload_ui_session(page, srv.base, vb)
        _logout_ui(page)

        _login_ui(page, "tester", "Password123!")
        aid = _upload_ui_session(page, srv.base, va)
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (320, 240), (30, 120, 180)).save(buf, format="PNG")
        csrf = page.evaluate("fetch('/api/auth/me').then(r => r.json()).then(j => j.csrf_token)")
        photo = page.request.post(
            srv.base + "/api/media/upload",
            headers={"X-CSRF-Token": csrf},
            multipart={"file": {"name": "acct_a_photo.png", "mimeType": "image/png", "buffer": buf.getvalue()}},
        )
        assert photo.status in (200, 201), photo.text()
        pid = photo.json()["item"]["id"]
        page.reload()
        page.wait_for_selector(f'[data-media-id="{aid}"] img', timeout=10000)
        page.wait_for_function(
            f"() => [...document.querySelectorAll('[data-media-id=\"{aid}\"] img')].every(i => i.complete && i.naturalWidth > 0)",
            timeout=10000,
        )
        # Open and close both viewers so their download links and poster are populated.
        page.click(f'#mediaGrid [data-media-id="{pid}"]')
        page.wait_for_function(
            "id => (document.getElementById('qlPhotoDownload').getAttribute('href') || '').includes(id)",
            arg=pid, timeout=10000,
        )
        page.keyboard.press("Escape")
        page.wait_for_selector(".ql-overlay", state="hidden", timeout=10000)
        page.click(f'#mediaGrid [data-media-id="{aid}"]')
        page.wait_for_function(
            """id => {
              const link = document.getElementById('qlVideoDownload');
              const video = document.getElementById('qlVideoEl');
              return link && video && (link.getAttribute('href') || '').includes(id)
                && (video.getAttribute('poster') || '').includes(id);
            }""",
            arg=aid, timeout=10000,
        )
        page.keyboard.press("Escape")
        page.wait_for_selector(".ql-overlay", state="hidden", timeout=10000)
        assert page.evaluate(MEDIA_ATTRS_FOR, [aid, pid]), "test did not populate previous account media"

        _logout_ui(page)
        thumb_responses.clear()

        # Logout must drop the previous account's rendered media from this tab.
        assert page.evaluate(ALL_MEDIA_NODES) == 0, "previous account's media nodes remain after logout"
        assert page.evaluate(MEDIA_ATTRS_FOR, [aid, pid]) == []

        # Hold B's list response so the gap between login and fresh data is observable
        # (on the live site this gap is the network round trip).
        held = []
        page.route("**/api/v1/media?**", lambda route: held.append(route))
        _login_ui(page, "userb", "PasswordB123!")
        seen_before_release: list[list[str]] = []
        for _ in range(6):
            page.wait_for_timeout(150)
            seen_before_release.append(page.evaluate(VISIBLE_CARDS))
        assert held, "B's list request was not observed"
        assert page.evaluate(MEDIA_ATTRS_FOR, [aid, pid]) == []
        for h in held:
            h.continue_()
        page.unroute("**/api/v1/media?**")
        page.wait_for_selector(f'[data-media-id="{bid}"]', timeout=10000)
        page.wait_for_timeout(500)
        after = page.evaluate(VISIBLE_CARDS)

        leaked = [ids for ids in seen_before_release if aid in ids]
        assert not leaked, f"previous account's thumbnail card visible to B before B's list arrived: {leaked}"
        assert aid not in after, after
        assert bid in after, after
        assert page.evaluate(MEDIA_ATTRS_FOR, [aid, pid]) == []
        assert not [u for u, _s in thumb_responses if aid in u], f"B session requested A thumbnail: {thumb_responses}"
        assert errors == [], errors
        browser.close()


def test_other_tab_drops_previous_account_media_after_logout_and_switch(tmp_path: Path):
    from playwright.sync_api import sync_playwright

    with _Server(tmp_path) as srv, sync_playwright() as p:
        va, vb = _setup_two_users(srv, tmp_path)
        browser = _launch(p)
        ctx = browser.new_context(viewport={"width": 1400, "height": 900})
        tab1 = ctx.new_page()
        tab1.goto(srv.base)
        tab1.wait_for_selector("#loginUsername", state="visible")
        _login_ui(tab1, "userb", "PasswordB123!")
        bid = _upload_ui_session(tab1, srv.base, vb)
        _logout_ui(tab1)
        _login_ui(tab1, "tester", "Password123!")
        aid = _upload_ui_session(tab1, srv.base, va)
        tab1.reload()
        tab1.wait_for_selector(f'[data-media-id="{aid}"] img', timeout=10000)

        tab2 = ctx.new_page()
        tab2.goto(srv.base)
        tab2.wait_for_selector(f'[data-media-id="{aid}"] img', timeout=10000)

        _logout_ui(tab1)
        tab2.wait_for_function(
            "() => document.getElementById('loginView') ? !document.getElementById('loginView').hidden : document.getElementById('appShell').hidden",
            timeout=5000,
        )
        assert tab2.evaluate(ALL_MEDIA_NODES) == 0, "other tab still holds previous account media after logout"

        _login_ui(tab1, "userb", "PasswordB123!")
        tab2.wait_for_timeout(1500)
        assert aid not in tab2.evaluate(VISIBLE_CARDS)
        assert tab2.evaluate(ALL_MEDIA_NODES) == 0 or bid in tab2.evaluate(VISIBLE_CARDS)
        browser.close()


def test_without_broadcast_channel_tabs_do_not_reload_loop_and_still_switch(tmp_path: Path):
    from playwright.sync_api import sync_playwright

    with _Server(tmp_path) as srv, sync_playwright() as p:
        va, vb = _setup_two_users(srv, tmp_path)
        browser = _launch(p)
        try:
            ctx = browser.new_context(viewport={"width": 1400, "height": 900})
            ctx.add_init_script("""
                Object.defineProperty(window, 'BroadcastChannel', {value: undefined, configurable: true});
            """)
            tab1 = ctx.new_page()
            tab1.goto(srv.base)
            tab1.wait_for_selector("#loginUsername", state="visible")
            _login_ui(tab1, "userb", "PasswordB123!")
            bid = _upload_ui_session(tab1, srv.base, vb)
            _logout_ui(tab1)
            _login_ui(tab1, "tester", "Password123!")
            aid = _upload_ui_session(tab1, srv.base, va)
            tab1.reload()
            tab1.wait_for_selector(f'[data-media-id="{aid}"] img', timeout=10000)

            navigations = {"tab1": 0, "tab2": 0}

            def track(name, page):
                # Count document requests so in-page hash changes are not treated as reloads.
                def on_request(req):
                    if req.is_navigation_request() and req.frame == page.main_frame:
                        navigations[name] += 1
                page.on("request", on_request)

            tab2 = ctx.new_page()
            track("tab1", tab1)
            track("tab2", tab2)
            tab2.goto(srv.base)
            tab1.wait_for_timeout(5000)
            # The first tab2 navigation is its initial load, not a reload.
            reloads = {"tab1": navigations["tab1"], "tab2": navigations["tab2"] - 1}
            assert reloads == {"tab1": 0, "tab2": 0}, reloads
            for tab in (tab1, tab2):
                assert tab.evaluate("typeof BroadcastChannel") == "undefined"
                assert aid in tab.evaluate(VISIBLE_CARDS)
            me = tab1.evaluate("fetch('/api/auth/me').then(r => r.json())")
            signal = tab1.evaluate("JSON.parse(localStorage.getItem('vp_session_signal'))")
            assert signal["kind"] == "login"
            assert type(signal["userId"]) is int, signal

            # Switch the shared cookie directly to B, without a logout signal.
            tab1.context.clear_cookies()
            lr = tab1.request.post(
                srv.base + "/api/auth/login",
                data={"username": "userb", "password": "PasswordB123!"},
            )
            assert lr.ok, lr.text()
            tab1.reload()
            tab2.wait_for_selector(f'#mediaGrid [data-media-id="{bid}"]', timeout=10000)
            assert aid not in tab2.evaluate(VISIBLE_CARDS)
            assert tab2.evaluate(
                """id => [...document.querySelectorAll('[src], [href], [poster]')].filter(el =>
                    ['src', 'href', 'poster'].some(a => (el.getAttribute(a) || '').includes(id))).length""",
                aid,
            ) == 0

            _logout_ui(tab1)
            tab2.wait_for_selector("#loginUsername", state="visible", timeout=5000)
            assert tab2.evaluate(ALL_MEDIA_NODES) == 0
        finally:
            browser.close()


def test_server_denies_other_owner_media_bytes_and_thumbnails_are_not_stored(tmp_path: Path):
    from fastapi.testclient import TestClient
    from test_v161_d_features import _make_app

    app = _make_app(tmp_path)
    create_user(app.state.settings.db_path, "userb", "PasswordB123!")
    va = tmp_path / "acct_a.mp4"
    _make_normal_video(va, dur=2.0)
    with TestClient(app) as a, TestClient(app) as b, TestClient(app) as anon:
        la = a.post("/api/auth/login", json={"username": "tester", "password": "Password123!"})
        a.headers["X-CSRF-Token"] = la.json()["csrf_token"]
        with va.open("rb") as f:
            up = a.post("/api/media/upload", files={"file": (va.name, f, "video/mp4")})
        item = up.json()["item"]
        aid = item["id"]
        thumb = a.get(f"/api/media/{aid}/thumb")
        assert thumb.status_code == 200
        cc = thumb.headers.get("cache-control", "")
        assert "no-store" in cc and "private" in cc, cc
        scoped = a.get(a.get(f"/api/media/{aid}").json()["thumb_url"])
        assert scoped.status_code == 200
        assert scoped.headers["cache-control"] == "private, max-age=86400, stale-while-revalidate=2592000"
        lb = b.post("/api/auth/login", json={"username": "userb", "password": "PasswordB123!"})
        assert lb.status_code == 200
        for path in (str(scoped.request.url), f"/api/media/{aid}/thumb", f"/api/media/{aid}/preview", f"/api/media/{aid}/stream",
                     f"/api/media/{aid}/download"):
            rb = b.get(path)
            assert rb.status_code in (403, 404), (path, rb.status_code)
            ra = anon.get(path)
            assert ra.status_code == 401, (path, ra.status_code)

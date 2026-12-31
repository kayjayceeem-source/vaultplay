
"""v1.7.2: browser-cached thumbnails are scoped to one account and cleared on logout."""
from __future__ import annotations

import io
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from app.auth import create_user
from app.db import db_conn
from test_v161_d_features import _make_app

CACHE = "private, max-age=86400, stale-while-revalidate=2592000"


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (320, 240), (30, 120, 180)).save(buf, format="PNG")
    return buf.getvalue()


def _login(client: TestClient, username: str = "tester", password: str = "Password123!"):
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    client.headers["X-CSRF-Token"] = r.json()["csrf_token"]
    return r


def _upload(client: TestClient) -> dict:
    r = client.post("/api/media/upload", files={"file": ("photo.png", _png(), "image/png")})
    assert r.status_code in (200, 201), r.text
    mid = r.json()["item"]["id"]
    detail = client.get(f"/api/media/{mid}")
    assert detail.status_code == 200, detail.text
    return detail.json()


def test_versioned_account_thumbnails_are_private_and_invalidate_on_change(tmp_path: Path):
    app = _make_app(tmp_path)
    with TestClient(app) as c:
        login = _login(c)
        user_id = login.json()["user"]["id"]
        item = _upload(c)
        url = item["thumb_url"]
        assert f"/thumb/account/{user_id}/{item['thumb_rev']}" in url

        r = c.get(url, headers={"Accept": "image/webp"})
        assert r.status_code == 200
        assert r.headers["cache-control"] == CACHE
        assert "public" not in r.headers["cache-control"]
        not_modified = c.get(url, headers={"Accept": "image/webp", "If-None-Match": r.headers["etag"]})
        assert not_modified.status_code == 304
        assert not_modified.headers["cache-control"] == CACHE

        full = c.get(item["stream_url"])
        assert "no-store" in full.headers.get("cache-control", "")

        # A stale version must not create another long-lived cache entry.
        stale = url.rsplit("/", 1)[0] + "/old-version"
        assert "no-store" in c.get(stale).headers["cache-control"]

        with db_conn(app.state.settings.db_path) as con:
            con.execute("UPDATE media_items SET thumb_asset_id = ? WHERE id = ?", ("thb_changed", item["id"]))
        changed = c.get(f"/api/media/{item['id']}").json()
        assert changed["thumb_url"] != url
        assert changed["thumb_url"].endswith("/thb_changed")
        assert c.get(url).status_code == 404


def test_non_owner_cannot_fetch_account_scoped_thumbnail(tmp_path: Path):
    app = _make_app(tmp_path)
    create_user(app.state.settings.db_path, "userb", "PasswordB123!")
    with TestClient(app) as a, TestClient(app) as b, TestClient(app) as anon:
        _login(a)
        item = _upload(a)
        url = item["thumb_url"]
        etag = a.get(url).headers["etag"]

        lb = _login(b, "userb", "PasswordB123!")
        b_id = lb.json()["user"]["id"]
        forged = f"/api/media/{item['id']}/thumb/account/{b_id}/{item['thumb_rev']}"
        for path in (url, forged, f"/api/media/{item['id']}/thumb/account/{b_id}", f"/api/media/{item['id']}/thumb"):
            r = b.get(path, headers={"If-None-Match": etag})
            assert r.status_code in (403, 404), (path, r.status_code)
            assert "max-age" not in r.headers.get("cache-control", "")
        assert anon.get(url).status_code == 401


def test_logout_and_login_clear_browser_cache(tmp_path: Path):
    app = _make_app(tmp_path)
    create_user(app.state.settings.db_path, "userb", "PasswordB123!")
    with TestClient(app) as c:
        _login(c)
        out = c.post("/api/auth/logout")
        assert out.status_code == 200
        assert out.headers.get("clear-site-data") == '"cache"'
        assert c.post("/api/auth/logout").status_code == 401

        switched = _login(c, "userb", "PasswordB123!")
        assert switched.headers.get("clear-site-data") == '"cache"'

        with db_conn(app.state.settings.db_path) as con:
            con.execute("DELETE FROM sessions")
        expired = c.get("/api/auth/me")
        assert expired.status_code == 401
        assert expired.headers.get("clear-site-data") == '"cache"'


def test_browser_account_switch_does_not_request_or_render_previous_thumbnails(tmp_path: Path):
    from playwright.sync_api import sync_playwright
    from test_v161_d_behavior_extra import _Server, _launch
    from test_v163_account_switch import MEDIA_ATTRS_FOR, _login_ui, _logout_ui, _setup_two_users, _upload_ui_session

    with _Server(tmp_path) as srv, sync_playwright() as p:
        va, vb = _setup_two_users(srv, tmp_path)
        browser = _launch(p)
        ctx = browser.new_context(viewport={"width": 1400, "height": 900})
        page = ctx.new_page()
        errors: list[str] = []
        requests: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("request", lambda r: requests.append(r.url) if "/thumb" in r.url else None)

        page.goto(srv.base)
        _login_ui(page, "userb", "PasswordB123!")
        bid = _upload_ui_session(page, srv.base, vb)
        _logout_ui(page)

        _login_ui(page, "tester", "Password123!")
        aid = _upload_ui_session(page, srv.base, va)
        page.reload()
        loaded = """id => {
          const img = document.querySelector('#mediaGrid [data-media-id="' + id + '"] img');
          return !!img && img.complete && img.naturalWidth > 0;
        }"""
        page.wait_for_function(loaded, arg=aid, timeout=10000)
        a_img = page.locator(f'#mediaGrid [data-media-id="{aid}"] img').first
        a_url = a_img.get_attribute("data-thumb-src") or a_img.get_attribute("src")
        assert "/thumb/account/" in a_url

        # Reloading as the same account reuses the browser cache.
        page.reload()
        page.wait_for_function(loaded, arg=aid, timeout=10000)
        cached = page.evaluate(
            """id => performance.getEntriesByType('resource')
                 .filter(e => e.name.includes('/api/media/' + id + '/thumb'))
                 .map(e => ({transfer: e.transferSize, decoded: e.decodedBodySize}))""",
            aid,
        )
        assert cached and all(e["transfer"] == 0 and e["decoded"] > 0 for e in cached), cached

        with page.expect_response(lambda r: r.url.endswith("/api/auth/logout")) as logout:
            _logout_ui(page)
        assert logout.value.all_headers().get("clear-site-data") == '"cache"'

        # A must not leave cached bytes that the browser serves to B.
        requests.clear()
        _login_ui(page, "userb", "PasswordB123!")
        page.wait_for_function(loaded, arg=bid, timeout=10000)
        page.reload()
        page.wait_for_function(loaded, arg=bid, timeout=10000)

        assert not [u for u in requests if aid in u], requests
        assert page.evaluate(MEDIA_ATTRS_FOR, [aid]) == []
        b_img = page.locator(f'#mediaGrid [data-media-id="{bid}"] img').first
        b_url = b_img.get_attribute("data-thumb-src") or b_img.get_attribute("src")
        assert "/thumb/account/" in b_url and b_url != a_url

        # Even a direct request by B for A's exact URL is rejected, not served from cache.
        status = page.evaluate("url => fetch(url).then(r => r.status)", a_url)
        assert status in (403, 404)
        assert errors == []
        browser.close()

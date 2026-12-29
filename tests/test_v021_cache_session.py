"""v0.2.1 regressions: static cache busting and session persistence on reload."""

from __future__ import annotations

import re

from app import __version__

_ASSET_TAG = re.compile(r'<(?:link|script)\b[^>]*?(?:href|src)="(/static/[^"]+\.(?:css|js)(?:\?[^"]*)?)"')


def test_index_versions_every_static_asset(vp_env) -> None:
    client = vp_env["client"]
    token = vp_env["app"].state.asset_token
    assert token.startswith(__version__ + "-")

    html = client.get("/").text
    refs = _ASSET_TAG.findall(html)
    assert len(refs) >= 8, refs
    for ref in refs:
        assert ref.endswith("?v=" + token), ref
    assert "/static/styles.css?v=" + token in refs
    assert "/static/app.js?v=" + token in refs


def test_static_cache_control_depends_on_token(vp_env) -> None:
    client = vp_env["client"]
    token = vp_env["app"].state.asset_token

    for name in ("app.js", "styles.css", "api.js", "views.js"):
        versioned = client.get(f"/static/{name}?v={token}")
        assert versioned.status_code == 200
        assert versioned.headers["cache-control"] == "public, max-age=31536000, immutable"

        for url in (f"/static/{name}", f"/static/{name}?v=0.1.3-deadbeef"):
            plain = client.get(url)
            assert plain.status_code == 200
            assert plain.headers["cache-control"] == "no-cache, must-revalidate", url


def test_asset_token_is_deterministic(vp_env) -> None:
    from app.main import STATIC_DIR
    from app.static_assets import compute_asset_token

    first = compute_asset_token(STATIC_DIR, __version__)
    assert first == compute_asset_token(STATIC_DIR, __version__)
    assert first == vp_env["app"].state.asset_token


def test_session_survives_page_reload(vp_env) -> None:
    client = vp_env["client"]
    assert 'data-has-session="0"' in client.get("/").text

    login = client.post(
        "/api/auth/login",
        json={"username": vp_env["username"], "password": vp_env["password"]},
    )
    assert login.status_code == 200

    # Simulated reload: the browser re-requests GET / with the session cookie.
    reload_page = client.get("/")
    assert reload_page.status_code == 200
    assert 'data-has-session="1"' in reload_page.text
    assert reload_page.headers["cache-control"] == "private, no-store, no-transform"  # v1.6.3

    me = client.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json()["user"]["username"] == vp_env["username"]

    media = client.get("/api/media")
    assert media.status_code == 200

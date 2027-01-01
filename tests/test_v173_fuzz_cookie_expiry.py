"""Regression tests adopted from the v1.7.3 security fuzz review."""
from __future__ import annotations

import pytest

from fastapi.testclient import TestClient

from tests.conftest import login_client


def _client(vp_env, login=True):
    """Return HTTP 500 responses instead of raising server exceptions."""
    c = TestClient(vp_env["app"], raise_server_exceptions=False)
    if login:
        c.__enter__()
        token = login_client(c)
        c.headers["X-CSRF-Token"] = token
    return c

NETSCAPE = "# Netscape HTTP Cookie File\n"


@pytest.mark.parametrize("exp", ["9" * 400, "inf", "1e400", "-" + "9" * 400])
def test_cookie_expiry_overflow_does_not_break_cookie_status(vp_env, exp):
    c = _client(vp_env)
    data = (NETSCAPE + f".example.invalid\tTRUE\t/\tTRUE\t{exp}\tX\tY\n").encode()
    r = c.post("/api/downloads/cookies", files={"file": ("cookies.txt", data, "text/plain")})
    assert r.status_code < 500, (r.status_code, r.text[:100])
    s = c.get("/api/downloads/cookies")
    assert s.status_code == 200, (s.status_code, s.text[:100])
    # 다른 정상 쿠키로 덮어쓸 수 있어야 한다.
    ok = (NETSCAPE + ".example.invalid\tTRUE\t/\tTRUE\t1893456000\tX\tY\n").encode()
    assert c.post("/api/downloads/cookies", files={"file": ("cookies.txt", ok, "text/plain")}).status_code == 200

def test_stored_cookie_with_invalid_expiry_is_readable(vp_env):
    from app.crypto import encrypt_file
    from app.downloader_options import user_cookies_path

    c = _client(vp_env)
    bad = (NETSCAPE + ".example.invalid\tTRUE\t/\tTRUE\tinf\tX\tY\n").encode()
    rejected = c.post("/api/downloads/cookies", files={"file": ("cookies.txt", bad, "text/plain")})
    assert rejected.status_code == 400

    dst = user_cookies_path(vp_env["settings"], vp_env["user_id"])
    assert not dst.exists()
    dst.parent.mkdir(parents=True, exist_ok=True)
    plain = vp_env["settings"].db_path.parent / "legacy-cookie.txt"
    plain.write_bytes(bad)
    encrypt_file(plain, dst, vp_env["master_key"], vp_env["user_id"], f"cookies-{vp_env['user_id']}")
    plain.unlink()

    status = c.get("/api/downloads/cookies")
    assert status.status_code == 200, status.text
    assert status.json()["has_cookies"] is True

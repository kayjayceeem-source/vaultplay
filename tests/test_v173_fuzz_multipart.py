"""Regression tests adopted from the v1.7.3 security fuzz review."""
from __future__ import annotations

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


def test_upload_multipart_boundary_over_256_is_4xx_not_500(vp_env):
    c = _client(vp_env)
    for n in (257, 1000):
        b = "b" * n
        r = c.post("/api/media/upload", content=b"--" + b.encode(),
                   headers={"content-type": "multipart/form-data; boundary=" + b})
        assert 400 <= r.status_code < 500, (n, r.status_code, r.text[:100])

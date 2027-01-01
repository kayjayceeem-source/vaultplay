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


@pytest.mark.parametrize("url", [
    "https://" + "a" * 300 + ".invalid/",
    "https://" + "a" * 64 + ".invalid/",
    "http://[::1",
    "http://[zz]/",
])
@pytest.mark.parametrize("path", ["/api/downloads", "/api/downloads/probe"])
def test_download_url_parse_errors_are_4xx_not_500(vp_env, url, path):
    c = _client(vp_env)
    r = c.post(path, json={"url": url})
    assert 400 <= r.status_code < 500, (path, url[:40], r.status_code, r.text[:100])

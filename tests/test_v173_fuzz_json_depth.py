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


@pytest.mark.parametrize("depth", [1000, 3000])
def test_deeply_nested_json_validation_error_is_4xx_not_500(vp_env, depth):
    c = _client(vp_env)
    body = ('{"draft": ' + "[" * depth + "]" * depth + "}").encode()
    r = c.put("/api/v1/studio/draft", content=body, headers={"content-type": "application/json"})
    assert 400 <= r.status_code < 500, (depth, r.status_code)


def test_deeply_nested_json_unauthenticated_login_is_4xx(vp_env):
    anon = TestClient(vp_env["app"], raise_server_exceptions=False)
    body = ('{"username": ' + "[" * 1500 + "]" * 1500 + ', "password": "x"}').encode()
    r = anon.post("/api/auth/login", content=body, headers={"content-type": "application/json"})
    assert 400 <= r.status_code < 500, r.status_code

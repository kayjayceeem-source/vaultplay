"""Template API validation and size limits against the real server."""
from __future__ import annotations


import pytest
from fastapi.testclient import TestClient

from app.studio_templates import TEMPLATE_SCHEMA
from tests.conftest import login_client

ROUTES = ["/api/v1/studio/templates/export", "/api/v1/studio/templates/import"]


def _body(z_json: str) -> str:
    return (
        '{"schema": "' + TEMPLATE_SCHEMA + '", "overlays": '
        '[{"kind": "text", "text": "Hi", "start_sec": 0, "end_sec": 2, "z_index": ' + z_json + "}]}"
    )


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("bad", ['{"a": 1}', "[1]", "1e309", "-1e309", "NaN", '"inf"', '"abc"', "true", '""'])
def test_invalid_z_index_returns_400(vp_env, route, bad):
    with TestClient(vp_env["app"], raise_server_exceptions=False) as client:
        hdrs = {"X-CSRF-Token": login_client(client), "Content-Type": "application/json"}
        r = client.post(route, headers=hdrs, content=_body(bad))
        assert r.status_code == 400, r.text


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("good,expected", [("0", 0), ("3", 3), ("null", 0), ("500", 100)])
def test_valid_z_index_is_kept_or_clamped(vp_env, route, good, expected):
    with TestClient(vp_env["app"]) as client:
        hdrs = {"X-CSRF-Token": login_client(client), "Content-Type": "application/json"}
        r = client.post(route, headers=hdrs, content=_body(good))
        assert r.status_code == 200, r.text
        assert r.json()["overlays"][0]["z_index"] == expected

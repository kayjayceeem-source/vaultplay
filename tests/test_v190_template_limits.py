"""Template API validation and size limits against the real server."""
from __future__ import annotations


import pytest
from fastapi.testclient import TestClient

from app.studio_templates import MAX_TEMPLATE_BYTES, TEMPLATE_SCHEMA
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


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("chunked", [False, True])
def test_oversized_template_request_returns_413(vp_env, route, chunked):
    import json

    body = json.dumps({"schema": TEMPLATE_SCHEMA, "name": "x" * MAX_TEMPLATE_BYTES}).encode()
    with TestClient(vp_env["app"]) as client:
        hdrs = {"X-CSRF-Token": login_client(client), "Content-Type": "application/json"}
        content = iter([body[:1000], body[1000:]]) if chunked else body
        r = client.post(route, headers=hdrs, content=content)
        assert r.status_code == 413, r.text


def _fake_request(headers: dict[str, str], chunks: list[bytes]):
    reads = {"n": 0}

    async def receive():
        i = reads["n"]
        reads["n"] += 1
        if i >= len(chunks):
            return {"type": "http.request", "body": b"", "more_body": False}
        return {"type": "http.request", "body": chunks[i], "more_body": i + 1 < len(chunks)}

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
    }
    from starlette.requests import Request
    return Request(scope, receive), reads


def test_declared_oversize_is_rejected_without_reading():
    import asyncio
    from fastapi import HTTPException
    from app.routes_studio import _read_template_body

    req, reads = _fake_request({"content-length": "1000000"}, [b"{}"])
    with pytest.raises(HTTPException) as exc:
        asyncio.run(_read_template_body(req, "too large"))
    assert exc.value.status_code == 413
    assert reads["n"] == 0


def test_chunked_oversize_stops_reading_at_limit():
    import asyncio
    from fastapi import HTTPException
    from app.routes_studio import _read_template_body

    req, reads = _fake_request({}, [b" " * MAX_TEMPLATE_BYTES, b" ", b"never read"])
    with pytest.raises(HTTPException) as exc:
        asyncio.run(_read_template_body(req, "too large"))
    assert exc.value.status_code == 413
    assert reads["n"] == 2


def test_body_exactly_at_limit_is_accepted():
    import asyncio
    from app.routes_studio import _read_template_body

    body = b"{}" + b" " * (MAX_TEMPLATE_BYTES - 2)
    req, _ = _fake_request({"content-length": str(len(body))}, [body])
    assert asyncio.run(_read_template_body(req, "too large")) == {}

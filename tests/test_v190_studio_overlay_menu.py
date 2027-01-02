"""Tests for Feature 1: Studio overlay menu & registry endpoint."""
from __future__ import annotations

from fastapi.testclient import TestClient

from app.registries.studio_overlays import list_overlay_types, serialize_overlay_types, validate_overlay_item
from tests.conftest import login_client


def test_overlay_registry_serializes_builtin_types():
    items = serialize_overlay_types()
    kinds = {x["kind"] for x in items}
    assert {"text", "subtitle", "image", "blur"}.issubset(kinds)
    assert len(items) == len(list_overlay_types())
    assert validate_overlay_item({"kind": "text", "text": "hello"})["text"] == "hello"


def test_overlay_types_api_endpoint_requires_auth_and_lists_types(vp_env):
    with TestClient(vp_env["app"]) as client:
        assert client.get("/api/v1/studio/overlay-types").status_code in (401, 403)
        login_client(client)
        r = client.get("/api/v1/studio/overlay-types")
        assert r.status_code == 200
        kinds = {x["kind"] for x in r.json()["items"]}
        assert {"text", "subtitle", "image", "blur"}.issubset(kinds)

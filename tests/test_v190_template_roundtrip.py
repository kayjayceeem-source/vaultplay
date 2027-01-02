"""Imported Studio templates must produce valid render requests."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.studio import StudioRenderRequest
from app.studio_templates import TEMPLATE_SCHEMA
from tests.conftest import login_client


def _render_request(tpl: dict) -> StudioRenderRequest:
    return StudioRenderRequest.model_validate({
        "clips": [{
            "media_id": "m1", "in_sec": 0, "out_sec": 2,
            "transition": tpl["default_transition"],
            "transition_duration": tpl["default_transition_duration"],
        }],
        "aspect_ratio": tpl["aspect_ratio"],
        "fill_mode": tpl["fill_mode"],
        "overlays": tpl["overlays"],
    })


@pytest.mark.parametrize("fill,expected", [
    ("blur", "blur"), ("letterbox", "letterbox"), ("cover", "cover"), ("black", "letterbox"),
])
def test_template_export_import_validates_as_render_request(vp_env, fill, expected):
    with TestClient(vp_env["app"]) as client:
        hdrs = {"X-CSRF-Token": login_client(client)}
        exported = client.post("/api/v1/studio/templates/export", headers=hdrs, json={
            "fill_mode": fill,
            "default_transition": "wipe_left",
            "default_transition_duration": 0.5,
            "overlays": [
                {"kind": "text", "text": "Hello", "start_sec": 0, "end_sec": 2},
                {"kind": "subtitle", "text": "Caption", "start_sec": 0, "end_sec": 2},
                {"kind": "layout", "start_sec": 0, "end_sec": 2},
                {"kind": "video", "media_id": "private", "start_sec": 0, "end_sec": 2},
                {"kind": "pen", "overlay_asset_id": "a" * 32, "start_sec": 0, "end_sec": 2},
            ],
        })
        assert exported.status_code == 200, exported.text
        imported = client.post("/api/v1/studio/templates/import", headers=hdrs, json=exported.json())
        assert imported.status_code == 200, imported.text
        assert imported.json() == exported.json()
        req = _render_request(imported.json())
        assert req.fill_mode == expected
        assert [(o.kind, o.text) for o in req.overlays] == [("text", "Hello"), ("text", "Caption")]
        assert req.clips[0].transition == "wipe_left"


@pytest.mark.parametrize("extra", [
    {"overlays": [{"kind": "layout", "text": "PiP"}]},
    {"overlays": [{"kind": "text", "text": "End", "start_sec": 3600, "end_sec": 3600}]},
])
def test_template_import_rejects_overlays_that_cannot_render(vp_env, extra):
    with TestClient(vp_env["app"]) as client:
        hdrs = {"X-CSRF-Token": login_client(client)}
        r = client.post("/api/v1/studio/templates/import", headers=hdrs, json={"schema": TEMPLATE_SCHEMA, **extra})
        assert r.status_code == 400, r.text

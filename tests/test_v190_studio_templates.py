"""Tests for Feature 5: Studio template export/import sanitization & API."""
from __future__ import annotations

from fastapi.testclient import TestClient

from app.studio_templates import TEMPLATE_SCHEMA, export_studio_template, import_studio_template
from tests.conftest import login_client


def test_template_export_strips_private_media_refs_and_roundtrips():
    exported = export_studio_template({
        "name": "My Preset",
        "aspect_ratio": "9:16",
        "fill_mode": "cover",
        "default_transition": "crossfade",
        "default_transition_duration": 0.8,
        "overlays": [
            {"kind": "text", "text": "Hello", "media_id": "secret_mid", "path": "/etc/passwd", "fade_in": 0.3, "animation": "slide_up"},
            {"kind": "image", "media_id": "private_photo", "overlay_asset_id": "a" * 32},
        ],
    })
    assert exported["schema"] == TEMPLATE_SCHEMA
    assert len(exported["overlays"]) == 1
    ov = exported["overlays"][0]
    assert "media_id" not in ov and "path" not in ov and "overlay_asset_id" not in ov
    assert ov["animation"] == "slide_up" and ov["fade_in"] == 0.3
    reimported = import_studio_template(exported)
    assert reimported == exported


def test_template_api_endpoints_auth_and_validation(vp_env):
    with TestClient(vp_env["app"]) as client:
        assert client.post("/api/v1/studio/templates/export", json={}).status_code in (401, 403)
        csrf = login_client(client)
        hdrs = {"X-CSRF-Token": csrf}
        r_exp = client.post("/api/v1/studio/templates/export", headers=hdrs, json={
            "name": "Demo",
            "aspect_ratio": "16:9",
            "overlays": [{"kind": "text", "text": "Hi", "start_sec": 0, "end_sec": 2}],
        })
        assert r_exp.status_code == 200
        tpl = r_exp.json()
        r_imp = client.post("/api/v1/studio/templates/import", headers=hdrs, json=tpl)
        assert r_imp.status_code == 200
        assert r_imp.json()["schema"] == TEMPLATE_SCHEMA
        r_bad = client.post("/api/v1/studio/templates/import", headers=hdrs, json={"schema": "bad.v0"})
        assert r_bad.status_code == 400

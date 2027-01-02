"""Render submission validates pen and video overlay sources before queueing."""
from __future__ import annotations

import io
import subprocess

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.auth import create_user
from app.ffmpeg_bin import ffmpeg_bin
from tests.conftest import login_client


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (10, 120, 200)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture()
def env(vp_env, monkeypatch, tmp_path):
    app = vp_env["app"]
    create_user(vp_env["settings"].db_path, "other_user", "OtherPass123!", is_admin=False)
    video = tmp_path / "v.mp4"
    subprocess.run(
        [ffmpeg_bin(), "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=24:duration=1",
         "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(video)],
        check=True,
    )
    with TestClient(app) as c:
        hdrs = {"X-CSRF-Token": login_client(c)}

        def upload(name, data, mime):
            r = c.post("/api/media/upload", headers=hdrs, files={"file": (name, data, mime)})
            assert r.status_code in (200, 201), r.text
            return r.json()["item"]["id"]

        vid = upload("v.mp4", video.read_bytes(), "video/mp4")
        img = upload("p.png", _png(), "image/png")
        own = c.post("/api/v1/studio/overlays/png", headers=hdrs, files={"file": ("pen.png", _png(), "image/png")})
        assert own.status_code == 201, own.text
        other = TestClient(app)
        other_hdrs = {"X-CSRF-Token": login_client(other, username="other_user", password="OtherPass123!")}
        foreign = other.post("/api/v1/studio/overlays/png", headers=other_hdrs,
                             files={"file": ("pen.png", _png(), "image/png")})
        assert foreign.status_code == 201, foreign.text

        queued = []
        worker = app.state.studio_worker
        monkeypatch.setattr(worker._pool, "submit", lambda *a, **kw: queued.append(a))

        def render(overlay):
            return c.post("/api/v1/studio/render", headers=hdrs, json={
                "clips": [{"media_id": vid, "in_sec": 0, "out_sec": 1}],
                "overlays": [{"start_sec": 0, "end_sec": 1, **overlay}],
                "mode": "download",
            })

        yield {
            "render": render, "queued": queued, "vid": vid, "img": img,
            "own": own.json()["asset_id"], "foreign": foreign.json()["asset_id"],
        }


@pytest.mark.parametrize("case,status", [
    ("foreign_pen", 403),
    ("missing_pen", 403),
    ("pen_video_media", 400),
    ("video_image_media", 400),
])
def test_invalid_overlay_is_rejected_before_queueing(env, case, status):
    overlays = {
        "foreign_pen": {"kind": "pen", "overlay_asset_id": env["foreign"]},
        "missing_pen": {"kind": "pen", "overlay_asset_id": "f" * 32},
        "pen_video_media": {"kind": "pen", "media_id": env["vid"]},
        "video_image_media": {"kind": "video", "media_id": env["img"]},
    }
    r = env["render"](overlays[case])
    assert r.status_code == status, r.text
    assert env["queued"] == []


@pytest.mark.parametrize("case", ["pen_asset", "pen_image", "video"])
def test_valid_overlay_is_queued(env, case):
    overlays = {
        "pen_asset": {"kind": "pen", "overlay_asset_id": env["own"]},
        "pen_image": {"kind": "pen", "media_id": env["img"]},
        "video": {"kind": "video", "media_id": env["vid"]},
    }
    r = env["render"](overlays[case])
    assert r.status_code == 202, r.text
    assert len(env["queued"]) == 1

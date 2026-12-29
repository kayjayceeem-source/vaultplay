"""Scope addition 4: quick-edit crops must not add black borders."""
from __future__ import annotations

import subprocess
import time
from pathlib import Path

from tests.crop_border import black_border_thickness, new_black_border, probe_size

CROPS = {
    "4:3": {"x": 0.10, "y": 0.125, "w": 0.80, "h": 0.75},
    "1:1": {"x": 0.25, "y": 0.10, "w": 0.50, "h": 0.80},
    "free": {"x": 0.05, "y": 0.05, "w": 0.70, "h": 0.60},
}


def _make(path: Path, kind: str) -> None:
    if kind == "landscape":
        src = "testsrc2=size=1280x720:rate=30:duration=2"
        vf = []
    elif kind == "portrait":
        src = "testsrc2=size=720x1280:rate=30:duration=2"
        vf = []
    else:
        src = "testsrc2=size=1920x804:rate=30:duration=2"
        vf = ["-vf", "pad=1920:1080:0:138:black"]
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", src, *vf, "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)],
        check=True,
    )


def _login(env):
    r = env["client"].post("/api/auth/login", json={"username": env["username"], "password": env["password"]})
    assert r.status_code == 200
    return {"X-CSRF-Token": r.json()["csrf_token"]}


def _wait(client, job_id: str) -> dict:
    for _ in range(80):
        r = client.get("/api/v1/jobs/edit")
        body = r.json()
        items = body if isinstance(body, list) else (body.get("jobs") or body.get("items") or [])
        for job in items:
            if job.get("id") == job_id:
                if job.get("status") in ("done", "failed", "canceled"):
                    return job
        time.sleep(0.25)
    raise AssertionError("edit job timeout")


def test_quick_edit_crop_does_not_add_black_border(vp_env, tmp_path):
    csrf = _login(vp_env)
    client = vp_env["client"]
    failures = []
    for kind in ("landscape", "portrait", "letterbox"):
        src = tmp_path / f"{kind}.mp4"
        _make(src, kind)
        with src.open("rb") as fh:
            up = client.post("/api/media/upload", files={"file": (src.name, fh, "video/mp4")}, headers=csrf)
        assert up.status_code == 201, up.text
        mid = up.json()["item"]["id"]
        for rot in (0, 90):
            for label, crop in CROPS.items():
                r = client.post(
                    f"/api/media/{mid}/edit",
                    headers=csrf,
                    json={"rotate": rot, "crop": crop, "save_mode": "copy", "trim_mode": "accurate"},
                )
                assert r.status_code == 202, r.text
                job = _wait(client, r.json().get("id") or r.json().get("job_id"))
                assert job["status"] == "done", job
                out_id = job.get("result_media_id")
                dl = client.get(f"/api/media/{out_id}/download")
                assert dl.status_code == 200
                out = tmp_path / f"{kind}_{rot}_{label}.mp4"
                out.write_bytes(dl.content)
                added = new_black_border(src, out)
                if added > 0:
                    failures.append((kind, rot, label, probe_size(out), black_border_thickness(src), black_border_thickness(out)))
    assert failures == [], failures

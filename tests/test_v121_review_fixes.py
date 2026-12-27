"""Regression tests for the KeepPlay v1.2.1 security review (M1, L1-L4, I1-I4)."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import time
from collections import OrderedDict
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.auth import create_user
from app.config import Settings
from app.db import init_db, open_connection
from app.studio_render import _is_keyframe_aligned, resolve_canvas
from app.studio_warmup import StudioWarmupCache
from tests.conftest import login_client
from tests.test_v121_p0_and_features import _make_png, _make_video


def _upload(client: TestClient, headers: dict, path: Path, mime: str) -> str:
    with open(path, "rb") as f:
        r = client.post("/api/media/upload", files={"file": (path.name, f, mime)}, headers=headers)
    assert r.status_code in (200, 201), r.text
    return r.json()["item"]["id"]


def _login(app, settings, username: str) -> tuple[TestClient, dict]:
    create_user(settings.db_path, username, "Password123!", is_admin=False)
    c = TestClient(app)
    csrf = login_client(c, username, "Password123!")
    return c, {"X-CSRF-Token": csrf}


# ---- M1 ----
def test_m1_resolve_canvas_caps_extreme_dimensions():
    cases = [
        resolve_canvas("auto", "high", 50, 5000, resolution="1080p"),
        resolve_canvas("auto", "high", 100, 4000, resolution="4k"),
        resolve_canvas("auto", "high", 8000, 6000, resolution="original"),
        resolve_canvas("9:16", "high", 1080, 1920, resolution="4k"),
        resolve_canvas("auto", "high", 1, 100000, resolution="4k"),
    ]
    for w, h in cases:
        assert max(w, h) <= 3840, (w, h)
        assert w * h <= 3840 * 2160, (w, h)
        assert w >= 2 and h >= 2 and w % 2 == 0 and h % 2 == 0, (w, h)
    # Normal sizes are untouched.
    assert resolve_canvas("16:9", "standard", 1920, 1080, resolution="original") == (1920, 1080)
    assert resolve_canvas("9:16", "standard", 1920, 1080, resolution="4k") == (2160, 3840)
    # Aspect ratio preserved for the tall screenshot (50:5000 = 1:100).
    w, h = cases[0]
    assert abs((w / h) - (50 / 5000)) < 0.01


# ---- L1 ----
def test_l1_edit_replace_invalidates_warmup_cache(vp_env, tmp_path: Path):
    app, client, settings = vp_env["app"], vp_env["client"], vp_env["settings"]
    headers = {"X-CSRF-Token": login_client(client)}
    vid = tmp_path / "src.mp4"
    _make_video(vid, duration=2.0)
    mid = _upload(client, headers, vid, "video/mp4")
    uid = vp_env["user_id"]

    warmup = app.state.studio_warmup
    with sqlite3.connect(settings.db_path) as con:
        con.row_factory = sqlite3.Row
        row = dict(con.execute("SELECT * FROM media_items WHERE id = ?", (mid,)).fetchone())
    assert warmup.warm_sync(uid, row) is not None
    assert warmup.get(uid, mid) is not None

    r = client.post(f"/api/v1/media/{mid}/edit", headers=headers, json={"rotate": 90, "save_mode": "replace"})
    assert r.status_code == 202, r.text
    job_id = r.json()["id"]
    deadline = time.monotonic() + 60
    status = ""
    while time.monotonic() < deadline:
        jobs = client.get("/api/v1/jobs/edit").json()
        items = jobs["items"] if isinstance(jobs, dict) else jobs
        match = [j for j in items if j["id"] == job_id]
        status = match[0]["status"] if match else ""
        if status in ("done", "failed", "canceled"):
            break
        time.sleep(0.2)
    assert status == "done", status
    assert warmup.get(uid, mid) is None


# ---- L2 ----
def test_l2_replaced_db_file_is_reinitialized(tmp_path: Path):
    dbp = tmp_path / "d" / "app.db"
    init_db(dbp)
    con = open_connection(dbp)
    con.close()
    assert dbp.stat().st_mode & 0o777 == 0o600

    # Replace the DB file at the same path with a fresh 0644 delete-mode DB.
    for suffix in ("", "-wal", "-shm"):
        Path(str(dbp) + suffix).unlink(missing_ok=True)
    other = tmp_path / "other.db"
    with sqlite3.connect(other) as c:
        c.execute("PRAGMA journal_mode=DELETE")
        c.execute("CREATE TABLE t (x INTEGER)")
    os.replace(other, dbp)
    os.chmod(dbp, 0o644)

    con = open_connection(dbp)
    try:
        mode = con.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        con.close()
    assert dbp.stat().st_mode & 0o777 == 0o600
    assert str(mode).lower() == "wal"


# ---- L3, L4, I3 ----
def test_l3_l4_i3_studio_request_validation(vp_env, tmp_path: Path):
    app, client, settings = vp_env["app"], vp_env["client"], vp_env["settings"]
    headers = {"X-CSRF-Token": login_client(client)}
    vid = tmp_path / "clip.mp4"
    _make_video(vid, duration=2.0)
    mid = _upload(client, headers, vid, "video/mp4")
    png = tmp_path / "pic.png"
    _make_png(png)
    pid_img = _upload(client, headers, png, "image/png")
    audio = tmp_path / "tone.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=1", str(audio)],
        check=True,
    )
    aid = _upload(client, headers, audio, "audio/wav")

    base = {"clips": [{"media_id": mid, "in_sec": 0, "out_sec": 1.0}], "mode": "download"}
    # L3: audio used as an image overlay -> 400
    r = client.post(
        "/api/v1/studio/render",
        headers=headers,
        json={**base, "overlays": [{"kind": "image", "media_id": aid, "start_sec": 0, "end_sec": 1}]},
    )
    assert r.status_code == 400, r.text
    assert "image" in r.json()["detail"].lower()
    # A real image overlay is still accepted.
    r_ok = client.post(
        "/api/v1/studio/render",
        headers=headers,
        json={**base, "overlays": [{"kind": "image", "media_id": pid_img, "start_sec": 0, "end_sec": 1}]},
    )
    assert r_ok.status_code == 202, r_ok.text

    # L4: prerender accepts 4:3 like the render request.
    r4 = client.post(
        "/api/studio/prerender-segment",
        headers=headers,
        json={"media_id": mid, "in_sec": 0, "out_sec": 1.0, "aspect_ratio": "4:3"},
    )
    assert r4.status_code != 422, r4.text
    assert r4.status_code == 200, r4.text

    # I3: another user's project id falls back to the caller's active project.
    bob, bob_headers = _login(app, settings, "bob")
    bob_vid = _upload(bob, bob_headers, vid, "video/mp4")
    assert bob_vid
    bob_active = _create_project(bob, bob_headers)
    alice_active = _create_project(client, headers)
    assert bob_active and alice_active and bob_active != alice_active
    r3 = client.post("/api/v1/studio/render", headers=headers, json={**base, "project_id": bob_active})
    assert r3.status_code == 202, r3.text
    assert r3.json()["project_id"] == alice_active
    assert r3.json()["project_id"] != bob_active
    # Own project id is kept.
    # Own project id is kept (checked directly to avoid the per-user render queue limit).
    worker = app.state.studio_worker
    assert worker._resolve_owned_project_id(vp_env["user_id"], alice_active) == alice_active
    assert worker._resolve_owned_project_id(vp_env["user_id"], "missing-project") == alice_active


def _create_project(client: TestClient, headers: dict) -> str:
    r = client.post("/api/v1/studio/projects/from-state", json={"title": "p", "state": {"clips": []}}, headers=headers)
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


# ---- I1 ----
def test_i1_hash_only_query_does_not_match_all_tagged_media(vp_env, tmp_path: Path):
    client = vp_env["client"]
    headers = {"X-CSRF-Token": login_client(client)}
    vid = tmp_path / "tagged.mp4"
    _make_video(vid, duration=1.0)
    mid = _upload(client, headers, vid, "video/mp4")
    assert client.patch(f"/api/media/{mid}", json={"tags": ["cat"]}, headers=headers).status_code == 200

    r = client.get("/api/media", params={"q": "###"})
    assert r.status_code == 200, r.text
    assert mid not in {x["id"] for x in r.json()["items"]}
    # Normal hashtag search still works.
    assert mid in {x["id"] for x in client.get("/api/media", params={"q": "#cat"}).json()["items"]}


# ---- I2 ----
def test_i2_segment_versions_are_popped_on_cleanup(tmp_path: Path):
    settings = Settings(vault_dir=tmp_path / "v", inbox_dir=tmp_path / "in", db_path=tmp_path / "v" / "v.db")
    (tmp_path / "v").mkdir()
    init_db(settings.db_path)
    cache = StudioWarmupCache(settings=settings, master_key=b"k" * 32, max_bytes_per_user=10**9)
    try:
        cache._root_dir.mkdir(parents=True, exist_ok=True)

        def add_seg(uid: int, sk: str, mid: str) -> None:
            p = cache._root_dir / f"u{uid}_{sk}.mp4"
            p.write_bytes(b"S" * 10)
            cache._segments.setdefault(uid, OrderedDict())[sk] = (p, 10, time.monotonic())
            cache._seg_media[(uid, sk)] = mid
            cache._seg_version[(uid, sk)] = "v1"

        with cache._lock:
            add_seg(1, "s1", "m1")
            add_seg(1, "s2", "m2")
        cache.invalidate_media("m1", 1)
        assert (1, "s1") not in cache._seg_version
        assert (1, "s2") in cache._seg_version

        cache._max_items = 1
        with cache._lock:
            add_seg(1, "s3", "m3")
            cache._evict_user_locked(1)
        live = {(1, sk) for sk in cache._segments.get(1, {})}
        assert set(k for k in cache._seg_version if k[0] == 1) <= live

        with cache._lock:
            add_seg(2, "s9", "m9")
        cache.clear_user(1)
        assert not any(k[0] == 1 for k in cache._seg_version)
        assert (2, "s9") in cache._seg_version
    finally:
        cache.stop()


# ---- I4 ----
def test_i4_na_packet_timestamp_is_not_treated_as_zero(tmp_path: Path):
    fake = subprocess.CompletedProcess(args=[], returncode=0, stdout="N/A,N/A\n", stderr="")
    with patch("app.studio_render.subprocess.run", return_value=fake):
        assert _is_keyframe_aligned(tmp_path / "x.mp4", 0.10) is False
    real = subprocess.CompletedProcess(args=[], returncode=0, stdout="N/A,0.100000\n", stderr="")
    with patch("app.studio_render.subprocess.run", return_value=real):
        assert _is_keyframe_aligned(tmp_path / "x.mp4", 0.10) is True

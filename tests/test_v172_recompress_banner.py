"""v1.7.2: the bloated-edit banner must not offer the same edit copies again after compression.

Repro: an edit copy whose parent is very small stays larger than parent * 1.4 even after
compression, so the size rule alone kept listing it (and pressing again skipped it).
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from app.db import db_conn, db_write_conn
from test_v161_d_features import _make_high_bitrate_video, _make_tiny_compressed_video
from test_v161_d_behavior_extra import _Server, _launch, _login_upload, _api_json


def _settled(srv, media_id: str):
    with db_conn(srv.app.state.settings.db_path) as conn:
        r = conn.execute(
            "SELECT video_asset_id, compress_settled_asset_id FROM media_items WHERE id = ?", (media_id,)
        ).fetchone()
    return r["video_asset_id"], r["compress_settled_asset_id"]


def _press_banner(page):
    page.locator('[data-testid="bloated-edits-compress-btn"]').click()
    page.locator('[data-testid="confirm-ok"]').wait_for(state="visible", timeout=5000)
    with page.expect_response(lambda r: r.url.endswith("/api/media/bloated-edits/compress")) as resp:
        page.locator('[data-testid="confirm-ok"]').click()
    return resp.value.json()


def _banner_after_reload(page, base):
    with page.expect_response(lambda r: r.url.endswith("/api/media/bloated-edits"), timeout=8000):
        page.goto(base, wait_until="networkidle")
    page.wait_for_timeout(300)
    return page.locator('[data-testid="bloated-edits-banner"]').is_visible()


def test_bloated_banner_does_not_return_after_compress_and_reload(tmp_path: Path):
    from playwright.sync_api import sync_playwright

    parent = tmp_path / "parent_tiny.mp4"
    edit = tmp_path / "bloated_edit.mp4"
    _make_tiny_compressed_video(parent, dur=3.0)
    _make_high_bitrate_video(edit, dur=3.0)
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        csrf, (pid, eid) = _login_upload(page, srv.base, [(parent, "video/mp4"), (edit, "video/mp4")])
        with db_write_conn(srv.app.state.settings.db_path) as conn:
            conn.execute("UPDATE media_items SET parent_media_id = ? WHERE id = ?", (pid, eid))

        page.goto(srv.base, wait_until="networkidle")
        banner = page.locator('[data-testid="bloated-edits-banner"]')
        banner.wait_for(state="visible", timeout=8000)

        data = _press_banner(page)
        assert data["replaced"] == 1, data
        banner.wait_for(state="hidden", timeout=8000)
        video_asset, settled = _settled(srv, eid)
        assert settled == video_asset

        # Reload: the same edit copy must not be offered again.
        assert not _banner_after_reload(page, srv.base), "banner came back for an already compressed edit"
        scan = _api_json(page, srv.base, "/api/media/bloated-edits")
        assert scan["count"] == 0 and all(i["id"] != eid for i in scan["items"]), scan

        # Pressing the endpoint again does no work and changes nothing.
        again = page.request.post(
            srv.base + "/api/media/bloated-edits/compress", headers={"X-CSRF-Token": csrf, "X-Confirm-Destructive": "1"}
        ).json()
        assert again["replaced"] == 0 and again["results"] == [], again
        assert _settled(srv, eid) == (video_asset, settled)
        browser.close()


def test_bloated_banner_returns_after_the_edit_copy_changes(tmp_path: Path):
    """A settled copy becomes eligible again once its file is replaced (new video_asset_id)."""
    from fastapi.testclient import TestClient

    parent = tmp_path / "parent_tiny.mp4"
    edit = tmp_path / "bloated_edit.mp4"
    _make_tiny_compressed_video(parent, dur=3.0)
    _make_high_bitrate_video(edit, dur=3.0)
    with _Server(tmp_path) as srv:
        c = TestClient(srv.app)
        lr = c.post("/api/auth/login", json={"username": "tester", "password": "Password123!"})
        c.headers["X-CSRF-Token"] = lr.json()["csrf_token"]
        with parent.open("rb") as f:
            pid = c.post("/api/media/upload", files={"file": (parent.name, f, "video/mp4")}).json()["item"]["id"]
        with edit.open("rb") as f:
            eid = c.post("/api/media/upload", files={"file": (edit.name, f, "video/mp4")}).json()["item"]["id"]
        with db_write_conn(srv.app.state.settings.db_path) as conn:
            conn.execute("UPDATE media_items SET parent_media_id = ? WHERE id = ?", (pid, eid))
        assert c.get("/api/media/bloated-edits").json()["count"] == 1
        assert c.post("/api/media/bloated-edits/compress", headers={"X-Confirm-Destructive": "1"}).json()["replaced"] == 1
        assert c.get("/api/media/bloated-edits").json()["count"] == 0

        # Simulate a later re-edit that stores a new bloated file: point at the parent's asset? No:
        # Point the marker at an older asset id so it no longer matches the current file.
        with db_write_conn(srv.app.state.settings.db_path) as conn:
            conn.execute(
                "UPDATE media_items SET compress_settled_asset_id = 'older-asset', plain_size = 1620395 WHERE id = ?",
                (eid,),
            )
        assert c.get("/api/media/bloated-edits").json()["count"] == 1


def test_bloated_scan_hides_copies_compressed_before_marker_existed(tmp_path: Path):
    """Legacy rows (no marker) that are already near the encoder target are not offered."""
    from fastapi.testclient import TestClient

    parent = tmp_path / "parent_tiny.mp4"
    edit = tmp_path / "bloated_edit.mp4"
    _make_tiny_compressed_video(parent, dur=3.0)
    _make_high_bitrate_video(edit, dur=3.0)
    with _Server(tmp_path) as srv:
        c = TestClient(srv.app)
        lr = c.post("/api/auth/login", json={"username": "tester", "password": "Password123!"})
        c.headers["X-CSRF-Token"] = lr.json()["csrf_token"]
        with parent.open("rb") as f:
            pid = c.post("/api/media/upload", files={"file": (parent.name, f, "video/mp4")}).json()["item"]["id"]
        with edit.open("rb") as f:
            eid = c.post("/api/media/upload", files={"file": (edit.name, f, "video/mp4")}).json()["item"]["id"]
        with db_write_conn(srv.app.state.settings.db_path) as conn:
            conn.execute("UPDATE media_items SET parent_media_id = ? WHERE id = ?", (pid, eid))
        assert c.post("/api/media/bloated-edits/compress", headers={"X-Confirm-Destructive": "1"}).json()["replaced"] == 1
        with db_write_conn(srv.app.state.settings.db_path) as conn:
            conn.execute("UPDATE media_items SET compress_settled_asset_id = NULL WHERE id = ?", (eid,))
        assert c.get("/api/media/bloated-edits").json()["count"] == 0


def test_bloated_banner_trimmed_copy_of_long_parent_is_not_reoffered(tmp_path: Path):
    """Short trim of a long, well-compressed parent: duration scaling makes expected_max small."""
    from fastapi.testclient import TestClient
    from test_v161_d_behavior_extra import _Server

    parent = tmp_path / "parent_long.mp4"
    child = tmp_path / "trim_bloated.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
         "testsrc2=size=1280x720:rate=30:duration=120", "-c:v", "libsvtav1", "-preset", "10", "-crf", "40",
         "-pix_fmt", "yuv420p", str(parent)],
        check=True, capture_output=True,
    )
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-ss", "10", "-t", "3", "-i", str(parent),
         "-c:v", "libx264", "-preset", "ultrafast", "-crf", "4", "-pix_fmt", "yuv420p", str(child)],
        check=True,
    )
    with _Server(tmp_path) as srv:
        c = TestClient(srv.app)
        lr = c.post("/api/auth/login", json={"username": "tester", "password": "Password123!"})
        c.headers["X-CSRF-Token"] = lr.json()["csrf_token"]
        with parent.open("rb") as f:
            pid = c.post("/api/media/upload", files={"file": (parent.name, f, "video/mp4")}).json()["item"]["id"]
        with child.open("rb") as f:
            cid = c.post("/api/media/upload", files={"file": (child.name, f, "video/mp4")}).json()["item"]["id"]
        with db_write_conn(srv.app.state.settings.db_path) as conn:
            conn.execute("UPDATE media_items SET parent_media_id = ? WHERE id = ?", (pid, cid))
        before = c.get("/api/media/bloated-edits").json()
        assert before["count"] == 1, before
        run = c.post("/api/media/bloated-edits/compress", headers={"X-Confirm-Destructive": "1"}).json()
        assert run["replaced"] == 1, run
        after_size = run["results"][0]["after_bytes"]
        # The compressed trim is still above the parent-scaled limit; only the marker hides it.
        assert after_size > before["items"][0]["expected_max_bytes"], (after_size, before["items"][0])
        assert c.get("/api/media/bloated-edits").json()["count"] == 0

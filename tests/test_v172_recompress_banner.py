"""v1.7.2: the bloated-edit banner must not offer the same edit copies again after compression.

Repro: an edit copy whose parent is very small stays larger than parent * 1.4 even after
compression, so the size rule alone kept listing it (and pressing again skipped it).
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from app.compress import estimate_compression_row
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

        # Simulate a later re-edit that stores a new bloated file.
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
        # Legacy detection depends on recorded size, not on the encoder that produced it.
        # Use a deterministic size near the encoder target, still larger than the parent limit.
        with db_write_conn(srv.app.state.settings.db_path) as conn:
            conn.execute(
                "UPDATE media_items SET compress_settled_asset_id = NULL, plain_size = ? WHERE id = ?",
                (330_000, eid),
            )
        assert c.get("/api/media/bloated-edits").json()["count"] == 0

        # A legacy copy that can still save substantial space remains eligible.
        with db_write_conn(srv.app.state.settings.db_path) as conn:
            conn.execute("UPDATE media_items SET plain_size = ? WHERE id = ?", (700_000, eid))
        assert c.get("/api/media/bloated-edits").json()["count"] == 1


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

@pytest.mark.parametrize("entry", ["banner", "single-copy", "bulk-copy", "bulk-overwrite"])
def test_every_compression_entry_stays_dismissed_after_reload(tmp_path: Path, entry: str):
    """Real clicks through each entry; the compressed file may still exceed the old size thresholds."""
    from playwright.sync_api import sync_playwright
    from test_v161_review_ui import _select_card, _wait_estimate

    parent = tmp_path / "parent_tiny.mp4"
    first = tmp_path / "edit_one.mp4"
    second = tmp_path / "edit_two.mp4"
    _make_tiny_compressed_video(parent, dur=3.0)
    _make_high_bitrate_video(first, dur=3.0)
    files = [(parent, "video/mp4"), (first, "video/mp4")]
    if entry in ("banner", "bulk-copy", "bulk-overwrite"):
        _make_high_bitrate_video(second, dur=3.5)
        files.append((second, "video/mp4"))

    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        csrf, ids = _login_upload(page, srv.base, files)
        pid, edits = ids[0], ids[1:]
        db = srv.app.state.settings.db_path
        with db_write_conn(db) as conn:
            for eid in edits:
                conn.execute("UPDATE media_items SET parent_media_id = ? WHERE id = ?", (pid, eid))

        page.goto(srv.base, wait_until="networkidle")
        banner = page.locator('[data-testid="bloated-edits-banner"]')
        banner.wait_for(state="visible", timeout=8000)
        assert f"편집본 {len(edits)}개" in page.locator("#bloatedEditsText").inner_text()

        if entry == "banner":
            results = _press_banner(page)["results"]
        else:
            if entry == "single-copy":
                page.locator(f'[data-testid="media-card"][data-media-id="{edits[0]}"]').first.click()
                page.locator('[data-testid="ql-compress-btn"]').click()
            else:
                for eid in edits:
                    _select_card(page, eid)
                page.locator("#bulkCompressBtn").click()
            page.locator('[data-testid="compress-modal"]').wait_for(state="visible", timeout=5000)
            _wait_estimate(page)
            page.locator('[data-testid="compress-codec-select"]').select_option("h264")
            page.wait_for_function(
                "() => !document.getElementById('compressRunBtn').disabled", timeout=15000
            )
            if entry == "bulk-overwrite":
                page.locator("#compressModeOverwrite").check()
            with page.expect_response(lambda r: r.url.endswith("/api/media/compress/batch"), timeout=60000) as resp:
                page.locator('[data-testid="compress-run-btn"]').click()
                if entry == "bulk-overwrite":
                    page.locator('[data-testid="confirm-ok"]').click()
            results = resp.value.json()["results"]

        assert len(results) == len(edits), results
        assert all(r["ok"] and not r.get("skipped") for r in results), results
        banner.wait_for(state="hidden", timeout=8000)

        # Reproduce the live case: a compressed result is still above both size thresholds.
        touched = sorted({eid for eid in edits} | {r["result_media_id"] for r in results})
        with db_write_conn(db) as conn:
            for mid in touched:
                if entry.endswith("-copy") and mid in edits:
                    continue
                conn.execute("UPDATE media_items SET plain_size = 700000 WHERE id = ?", (mid,))
            for mid in touched:
                row = dict(conn.execute("SELECT * FROM media_items WHERE id = ?", (mid,)).fetchone())
                assert not estimate_compression_row(row, codec="h264")["skip"]

        with page.expect_response(lambda r: r.url.endswith("/api/media/bloated-edits"), timeout=8000) as reloaded:
            page.reload(wait_until="networkidle")
        assert _api_json(page, srv.base, "/api/media/bloated-edits")["count"] == 0
        page.wait_for_function("() => document.getElementById('bloatedEditsBanner').hidden")

        # The server must also refuse to process these items again from the banner.
        again = page.request.post(
            srv.base + "/api/media/bloated-edits/compress",
            headers={"X-CSRF-Token": csrf, "X-Confirm-Destructive": "1"},
        ).json()
        assert again["results"] == [], again

        # A different edit copy that was never compressed is still offered, and only that one.
        fresh = tmp_path / "edit_fresh.mp4"
        _make_high_bitrate_video(fresh, dur=4.0)
        up = page.request.post(
            srv.base + "/api/media/upload",
            headers={"X-CSRF-Token": csrf},
            multipart={"file": {"name": fresh.name, "mimeType": "video/mp4", "buffer": fresh.read_bytes()}},
        )
        assert up.status in (200, 201), up.text()
        fid = up.json()["item"]["id"]
        with db_write_conn(db) as conn:
            conn.execute("UPDATE media_items SET parent_media_id = ? WHERE id = ?", (pid, fid))
        with page.expect_response(lambda r: r.url.endswith("/api/media/bloated-edits"), timeout=8000) as reloaded:
            page.reload(wait_until="networkidle")
        assert [i["id"] for i in _api_json(page, srv.base, "/api/media/bloated-edits")["items"]] == [fid]
        banner.wait_for(state="visible", timeout=8000)
        assert "편집본 1개" in page.locator("#bloatedEditsText").inner_text()
        browser.close()


def test_failed_compression_remains_eligible_and_skipped_attempt_settles(tmp_path: Path, monkeypatch):
    from fastapi.testclient import TestClient
    from app import compress

    parent = tmp_path / "parent_tiny.mp4"
    edit = tmp_path / "bloated_edit.mp4"
    _make_tiny_compressed_video(parent, dur=3.0)
    _make_high_bitrate_video(edit, dur=3.0)
    with _Server(tmp_path) as srv:
        c = TestClient(srv.app)
        lr = c.post("/api/auth/login", json={"username": "tester", "password": "Password123!"})
        c.headers["X-CSRF-Token"] = lr.json()["csrf_token"]
        uploaded = []
        for path in (parent, edit):
            with path.open("rb") as f:
                uploaded.append(c.post("/api/media/upload", files={"file": (path.name, f, "video/mp4")}).json()["item"]["id"])
        pid, eid = uploaded
        with db_write_conn(srv.app.state.settings.db_path) as conn:
            conn.execute("UPDATE media_items SET parent_media_id = ? WHERE id = ?", (pid, eid))

        monkeypatch.setattr(compress, "_reencode_same_resolution", lambda *a, **k: (False, "synthetic failure"))
        failed = c.post("/api/media/bloated-edits/compress", headers={"X-Confirm-Destructive": "1"}).json()
        assert failed["failed"] == 1
        assert c.get("/api/media/bloated-edits").json()["count"] == 1

        import shutil

        def no_savings(src, out, **kwargs):
            shutil.copyfile(src, out)
            return True, "libx264"

        monkeypatch.setattr(compress, "_reencode_same_resolution", no_savings)
        skipped = c.post("/api/media/bloated-edits/compress", headers={"X-Confirm-Destructive": "1"}).json()
        assert skipped["skipped"] == 1
        assert c.get("/api/media/bloated-edits").json()["count"] == 0


def test_migration_remembers_legacy_compressed_copies(tmp_path: Path):
    from fastapi.testclient import TestClient
    from app.db import init_db

    parent = tmp_path / "parent_tiny.mp4"
    edit = tmp_path / "bloated_edit.mp4"
    untouched = tmp_path / "untouched_edit.mp4"
    _make_tiny_compressed_video(parent, dur=3.0)
    _make_high_bitrate_video(edit, dur=3.0)
    _make_high_bitrate_video(untouched, dur=3.5)
    with _Server(tmp_path) as srv:
        c = TestClient(srv.app)
        lr = c.post("/api/auth/login", json={"username": "tester", "password": "Password123!"})
        c.headers["X-CSRF-Token"] = lr.json()["csrf_token"]
        uploaded = []
        for path in (parent, edit, untouched):
            with path.open("rb") as f:
                uploaded.append(c.post("/api/media/upload", files={"file": (path.name, f, "video/mp4")}).json()["item"]["id"])
        pid, eid, uid = uploaded
        db = srv.app.state.settings.db_path
        with db_write_conn(db) as conn:
            for mid in (eid, uid):
                conn.execute("UPDATE media_items SET parent_media_id = ? WHERE id = ?", (pid, mid))
        r = c.post(f"/api/media/{eid}/compress", json={"codec": "h264", "save_mode": "copy"}).json()
        assert r["ok"] and not r["skipped"], r
        copy_id = r["result_media_id"]

        # Recreate a pre-v1.7.2 database, then run the startup migration.
        with db_write_conn(db) as conn:
            conn.execute("UPDATE media_items SET plain_size = 700000 WHERE id = ?", (copy_id,))
            conn.execute("ALTER TABLE media_items DROP COLUMN compress_settled_asset_id")
        init_db(db)
        scan = c.get("/api/media/bloated-edits").json()
        assert [i["id"] for i in scan["items"]] == [uid], scan
